import asyncio
import sys

import pytest


@pytest.fixture(autouse=True)
async def report_stalled_tasks(request: pytest.FixtureRequest) -> None:
    loop = asyncio.get_running_loop()

    def report() -> None:
        print(f"Pending tasks for {request.node.nodeid}:", file=sys.stderr)
        for task in asyncio.all_tasks(loop):
            print(repr(task), file=sys.stderr)
            task.print_stack(file=sys.stderr)

    # Keep the diagnostic armed through runner teardown; closing the loop removes it.
    loop.call_later(30, report)
