"""Read a native Claude compaction summary using the process's configured home."""

import json
import sys

from claude_agent_sdk import get_session_messages

if __name__ == "__main__":
    session_id, directory, summary_id = sys.argv[1:]
    summary = next(
        (
            message.message
            for message in get_session_messages(session_id, directory=directory)
            if message.uuid == summary_id
            and message.session_id == session_id
            and message.type == "user"
        ),
        None,
    )
    print(json.dumps(summary))
