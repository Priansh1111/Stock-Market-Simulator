"""Set a new password for someone who forgot theirs. Run on the server, from `backend`:

    .venv\\Scripts\\python.exe -m app.reset_password name@example.com
"""
import sys
from getpass import getpass

from .auth import Auth, AuthError
from .config import DB_PATH
from .db import make_sessions

if len(sys.argv) != 2:
    sys.exit(__doc__)
new = getpass("New password (nothing shows as you type): ")
if new != getpass("Same password again: "):
    sys.exit("The passwords don't match. Nothing was changed.")
try:
    Auth(make_sessions(f"sqlite:///{DB_PATH.as_posix()}")).reset_password(sys.argv[1], new)
except AuthError as e:
    sys.exit(f"{e}. Nothing was changed.")
print("Password changed. That account is now logged out on every device.")
