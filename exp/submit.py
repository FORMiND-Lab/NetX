"""Send candidate contents to the host clock; never trust agent mtimes."""
import json
from pathlib import Path
import socket
import sys


def submit(candidate, explanation="explanation.txt"):
    body = {"rtl": Path(candidate).read_text(),
            "explanation": Path(explanation).read_text() if Path(explanation).is_file() else ""}
    if Path('named_state_map.json').is_file():
        body['state_map'] = json.loads(Path('named_state_map.json').read_text())
    return request(body)


def request(body):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect("/relay/submit.sock")
        connection.sendall(json.dumps(body).encode() + b"\n")
        return json.loads(connection.makefile("rb").readline())


if __name__ == "__main__":
    print(json.dumps(submit(sys.argv[1] if len(sys.argv) > 1 else "candidate.sv")))
