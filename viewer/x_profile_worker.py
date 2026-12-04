"""Optional local X profile socket backed by the watcher's account pool."""

import asyncio
import json
import os
from pathlib import Path
import re
import socketserver
import stat
from time import monotonic

from .profile_lookup import profile_fields


class XProfiles(socketserver.StreamRequestHandler):
    next_request = 0.0

    def handle(self):
        self.connection.settimeout(3)
        try:
            line = self.rfile.readline(49)
            match = re.fullmatch(rb"([1-9][0-9]{0,29}) ([A-Za-z0-9_]{1,15})\n", line)
            profile = {}
            if match and monotonic() >= type(self).next_request:
                identifier, handle = (value.decode("ascii") for value in match.groups())
                try:
                    profile = asyncio.run(self.fetch(identifier, handle))
                    type(self).next_request = monotonic() + 1
                except Exception:
                    type(self).next_request = monotonic() + 15
            self.wfile.write(json.dumps(profile).encode("utf-8") + b"\n")
        except OSError:
            return

    @staticmethod
    async def fetch(identifier, handle):
        from twscrape import API
        pool = os.getenv("X_ACCOUNTS_DB", "/app/x-accounts/accounts.db")
        if not Path(pool).is_file():
            return {}
        api = API(pool, raise_when_no_account=True, wait_timeout=5, wait_interval=2)
        user = await asyncio.wait_for(api.user_by_login(handle), timeout=8)
        if user is None or str(user.id) != identifier:
            return {}
        return profile_fields({
            "name": user.displayname, "bio": user.rawDescription, "avatar": user.profileImageUrl,
            "created_at": user.created.isoformat() if user.created else None,
            "verified": bool(user.verified or getattr(user, "blue", False)),
            "followers": user.followersCount, "following": user.friendsCount, "posts": user.statusesCount,
        })


class UnixServer(socketserver.UnixStreamServer):
    def handle_error(self, request, client_address):
        # User payloads and account pool details must stay out of viewer logs.
        return


def main():
    path = Path(os.getenv("ARCHIVE_VIEWER_X_SOCKET", "/watch/viewer-x.sock"))
    os.umask(0o177)
    # An existing socket belongs to another process or needs operator inspection.
    with UnixServer(str(path), XProfiles) as server:
        info = path.lstat()
        try:
            server.serve_forever()
        finally:
            current = path.lstat()
            if stat.S_ISSOCK(current.st_mode) and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                path.unlink()


if __name__ == "__main__":
    main()
