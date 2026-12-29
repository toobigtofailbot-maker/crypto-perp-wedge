import copy
import os
from pathlib import Path
import pytest

from tools.hermes.a1_shadow.contracts import Rejected, digest
from tools.research_advisory import edgepath_quantitative_contract as c
from tools.research_advisory import edgepath_quantitative_review as review
from tools.research_advisory import edgepath_quantitative_worker as worker


def packet():
    rows = []
    for i in range(64):
        if 32 <= i < 36 or 52 <= i < 56:
            continue
        for j in range(2):
            x, y = (i % 7 - 3)/100, (i % 5 + j)/100
            row = dict(market=digest(j), time=1_700_000_000_000+i*900_000,
                       features=[x,y], fold="train" if i<32 else "valid" if i<52 else "infer")
            row["id"] = digest(row)
            if i < 32:
                row["target"] = x+y
            rows.append(row)
    return dict(schema="cpw_u03_numeric_v1", clock="15m", rows=sorted(rows,key=lambda r:(r["time"],r["market"])))


@pytest.mark.parametrize("fault", ["label", "order", "duplicate", "nan", "epoch", "clock"])
def test_bad_packet(fault):
    p = packet()
    rows = p["rows"]
    if fault == "label":
        rows[-1]["target"] = 0
    elif fault == "order":
        rows.reverse()
    elif fault == "duplicate":
        rows[0]["id"] = rows[1]["id"]
    elif fault == "nan":
        rows[0]["features"][1] = float("nan")
    elif fault == "epoch":
        rows[0]["market"] = digest(8)
    else:
        p["clock"] = "1h"
    with pytest.raises(Rejected):
        c.check_packet(p)


@pytest.mark.parametrize("event", ["socket.connect","subprocess.Popen","pickle.find_class","os.system"])
def test_denial(event):
    with pytest.raises(PermissionError):
        worker.deny(event, ())


def test_real_worker():
    p = packet()
    runtime = Path(os.environ["CPW_U03_RUNTIME"])
    result = review.run_worker(p, runtime)
    targets = {r["id"]:sum(r["features"]) for r in p["rows"] if r["fold"] == "valid"}
    decision = review.score(p,result,targets)
    assert decision["selected"] == 1
    # A changed validation target changes selection without entering the fit.
    valid = [r for r in p["rows"] if r["fold"] == "valid"]
    counterfactual = dict(zip((r["id"] for r in valid), result["models"][0]["predictions"]))
    assert review.score(p,result,counterfactual)["selected"] == 0
    from tools.research_advisory.edgepath_quantitative_native import choice
    def center(selected):
        trial = dict(state="SELECTED",id=digest(selected),
                     candidate=dict(key=["BTCUSDT",1,"15m"],graph=c.POLICY["features"][:selected+1]))
        return choice(review.Review(dict(trials=[trial]),{}),"BTCUSDT","15m")[1]
    assert center(decision["selected"]) == 100 and center(0) == 50
    unsupported = dict(state="SELECTED", id=digest(2),
                       candidate=dict(key=["BTCUSDT", 1, "15m"], graph=["unapproved"]))
    with pytest.raises(Rejected, match="UNSUPPORTED_NATIVE_STRUCTURE"):
        choice(review.Review(dict(trials=[unsupported]), {}), "BTCUSDT", "15m")
    changed = copy.deepcopy(p)
    row = changed["rows"][-1]
    row["features"][0] += .01
    row["id"] = digest({k:v for k,v in row.items() if k != "id"})
    later = review.run_worker(changed, runtime)
    assert later["ic"] == result["ic"]
    for before, after in zip(result["models"], later["models"], strict=True):
        assert before["coefficients"] == after["coefficients"]
        assert before["predictions"][:-1] == after["predictions"][:-1]
        assert before["predictions"][-1] != after["predictions"][-1]
    print("U03_NUMERIC", result, decision)
    for key in ("ic","ids","models"):
        bad = copy.deepcopy(result)
        if key == "ic":
            bad[key] = 1
        elif key == "ids":
            bad[key].reverse()
        else:
            bad[key][0]["predictions"][0] += 1
        with pytest.raises(Rejected):
            review.score(p,bad,targets)
    assert review.run_worker(p,runtime) == result


def test_worker_removal(tmp_path):
    with pytest.raises(Rejected, match="WORKER_PATH"):
        review.run_worker(packet(), tmp_path)


def test_worker_rejects_incomplete_and_unsafe(tmp_path):
    import sys
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "pycache_prefix", str(tmp_path))
        with pytest.raises(ValueError, match="bytecode cache"):
            worker.runtime()
    sample = packet()
    sample["rows"].pop()
    with pytest.raises(Rejected, match="SAMPLE_COUNT"):
        review.run_worker(sample, tmp_path)
    with pytest.raises(Rejected, match="PATH_TRAVERSAL"):
        review.run_worker(packet(), tmp_path / ".." / "other")
    with pytest.raises(PermissionError, match="write"):
        worker.deny("open", ("out", "w", os.O_CREAT | os.O_WRONLY))


def test_worker_denial_in_child(tmp_path):
    import subprocess
    script = Path(worker.__file__)
    command = ("import runpy,sys,socket; ns=runpy.run_path(sys.argv[1]); "
               "sys.addaudithook(ns['deny']);socket.socket()")
    import sys
    result = subprocess.run([sys.executable,"-I","-B","-c",command,str(script)],
                            cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode != 0 and b"PermissionError: socket.__new__" in result.stderr


def test_timeout(monkeypatch):
    monkeypatch.setitem(c.POLICY["budget"], "seconds", .001)
    import subprocess
    with pytest.raises(subprocess.TimeoutExpired):
        review.run_worker(packet(), Path(os.environ["CPW_U03_RUNTIME"]))
