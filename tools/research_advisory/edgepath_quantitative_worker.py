"""Fixed Windows fixture worker. No provider, code input or model persistence."""
import ast
import hashlib
import json
import os
from pathlib import Path
import sys

CAP = 1_048_576
ROOT = Path(__file__).resolve().parent
LOCK = Path(__file__).with_suffix(".lock.json")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tree(folder):
    if folder.lstat().st_file_attributes & 0x400:
        raise ValueError("linked code root")
    files = {}
    pending = [folder]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.stat(follow_symlinks=False).st_file_attributes & 0x400:
                    raise ValueError("linked code")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif not entry.name.endswith((".pyc", ".pyo")):
                    path = Path(entry.path)
                    files[path.relative_to(folder).as_posix()] = sha(path.read_bytes())
    return files


def runtime():
    # -B alone still reads installed caches. Direct every import to an absent prefix.
    if not sys.pycache_prefix or os.path.lexists(sys.pycache_prefix):
        raise ValueError("worker bytecode cache")
    lock = json.loads(LOCK.read_bytes())
    if (sys.platform, sys.version.split()[0]) != (lock["platform"], lock["python"]):
        raise ValueError("worker interpreter")
    site = ROOT / "worker/Lib/site-packages"
    for folder in (ROOT / "worker", site.parent):
        if folder.lstat().st_file_attributes & 0x400:
            raise ValueError("linked worker directory")
    if sha(json.dumps(tree(site), sort_keys=True).encode()) != lock["site_sha256"]:
        raise ValueError("distribution mismatch")
    for folder in ("rsrc", "qsrc"):
        if tree(ROOT / folder) != lock["trees"][folder]:
            raise ValueError("source mismatch")
    sys.path.extend([str(ROOT / "qsrc"), str(site)])


def deny(event, args):
    if event.startswith(("socket.", "subprocess.", "os.spawn", "os.exec", "os.system", "pickle.find_class")):
        raise PermissionError(event)
    if event == "open" and args[0] != os.devnull and (args[2] or 0) & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR):
        raise PermissionError("write")


def correlation(frame, pd):
    # Extract the exact pinned method. Importing its module initializes pandarallel,
    # provider settings and pickle caches. No other module statements are executed.
    path = ROOT / "rsrc/rdagent/scenarios/qlib/developer/factor_runner.py"
    source = path.read_bytes()
    if sha(source) != "2b633cdb652549c705592509c1292175d00c26ee1c27031fb19ea2c31dc5b170":
        raise ValueError("RD-Agent source")
    cls = next(x for x in ast.parse(source).body if isinstance(x, ast.ClassDef) and x.name == "QlibFactorRunner")
    method = next(x for x in cls.body if isinstance(x, ast.FunctionDef)
                  and x.name == "calculate_information_coefficient")
    scope = {"pd": pd}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), scope)
    return float(scope[method.name](None, frame, 1, 1).iloc[0])


def compute(packet):
    import numpy as np
    import pandas as pd
    from qlib.data.dataset import DatasetH
    from qlib.data.dataset.handler import DataHandlerLP
    from qlib.contrib.model.linear import LinearModel

    np.random.seed(17)
    rows = packet["rows"]
    train = [r for r in rows if r["fold"] == "train"]
    predict = [r for r in rows if r["fold"] != "train"]

    def frame(part):
        index = pd.MultiIndex.from_arrays([
            pd.to_datetime([r["time"] for r in part], utc=True, unit="ms").tz_localize(None),
            [r["market"] for r in part]], names=["datetime", "instrument"])
        return pd.DataFrame([r["features"] for r in part], index=index, columns=["return", "funding"])

    x, future = frame(train), frame(predict)
    if (x.std() == 0).any() or not np.isfinite(x.to_numpy()).all():
        raise ValueError("degenerate training features")
    ic = correlation(x, pd)
    if not np.isfinite(ic):
        raise ValueError("undefined correlation")
    models = []
    for width in (1, 2):
        fit = pd.concat({"feature": x.iloc[:, :width],
                         "label": pd.DataFrame({"return": [r["target"] for r in train]}, index=x.index)}, axis=1)
        inputs = pd.concat({"feature": future.iloc[:, :width]}, axis=1)
        model = LinearModel(estimator="ridge", alpha=0.01, include_valid=False)
        model.fit(DatasetH(handler=DataHandlerLP.from_df(fit), segments={"train": (None, None)}))
        result = model.predict(DatasetH(handler=DataHandlerLP.from_df(inputs), segments={"test": (None, None)}))
        if not result.index.equals(future.index):
            raise ValueError("inference index")
        models.append({"coefficients": [round(float(v), 14) for v in model.coef_],
                       "intercept": round(float(model.intercept_), 14),
                       "predictions": [round(float(v), 14) for v in result]})
    return {"schema": "cpw_u03_worker_result_v1", "packet": sha(json.dumps(
            packet, sort_keys=True, separators=(",", ":")).encode()), "ic": round(ic, 14),
            "ids": [r["id"] for r in predict], "models": models}


def main():
    import tempfile
    tempfile.tempdir = str(ROOT)
    sys.addaudithook(deny)
    raw = sys.stdin.buffer.read(CAP + 1)
    if not raw or len(raw) > CAP:
        raise ValueError("packet size")
    runtime()
    # Optional Qlib model modules print import notices to stdout.
    stream = sys.stdout
    sys.stdout = sys.stderr
    packet = json.loads(raw)
    if not 112 <= len(packet["rows"]) <= 448 or any(len(r["id"]) != 64 for r in packet["rows"]):
        raise ValueError("packet shape")
    output = json.dumps(compute(packet), allow_nan=False, separators=(",", ":")).encode()
    if len(output) > CAP:
        raise ValueError("result size")
    stream.buffer.write(output)


if __name__ == "__main__":
    main()
