"""Single-use local fixture flow. Never pass custody or a DSN to Prefect."""
from prefect import flow

from tools.hermes.a1_shadow.contracts import require
from tools.research_advisory.edgepath_quantitative_native import consume
from .research_factory_consumer import _local_prefect


def run_fixture(*, human_invocation=False, **arguments):
    require(human_invocation is True, "DEFAULT_OFF")
    _local_prefect()
    result = []

    @flow(name="edgepath-u03-test-only", retries=0, persist_result=False, log_prints=False)
    def manual():
        _local_prefect()
        try:
            result.append(consume(human_invocation=True, **arguments))
        except Exception:
            raise RuntimeError("U03 HOLD: reconcile before further action") from None

    manual()
    require(len(result) == 1, "HOLD")
    return result[0]
