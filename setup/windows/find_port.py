"""Print the first free TCP port at or above the given start port (default 8000)."""

import socket
import sys

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
while True:
    with socket.socket() as s:
        try:
            s.bind(("0.0.0.0", port))
            break
        except OSError:
            port += 1
print(port)
