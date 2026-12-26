"""Materialize the two main tips in a disposable Linux guest directory."""
from pathlib import Path
import os
import re
import subprocess
import sys
import zipfile


def checkout(bundle, destination):
    repos = ("website", "website-content")
    revisions = {}
    with zipfile.ZipFile(bundle) as files:
        if sum(f.file_size for f in files.infolist()) > 64 * 1024 * 1024:
            raise ValueError("Preview repositories exceed the transfer limit")
        for name in repos:
            root = destination / name
            root.mkdir()
            sha = files.read(f"{name}/revision").decode("ascii")
            if not re.fullmatch("[0-9a-f]{40}", sha):
                raise ValueError("Invalid preview source revision")

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "core.hooksPath=/dev/null", "-C", root, *args],
                    env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                         "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"},
                    text=True,
                ).strip()

            git("init", "-q", "--template=", "-b", "main")
            for item in files.infolist():
                if not item.filename.startswith(f"{name}/objects/"):
                    continue
                obj = item.filename[len(name) + 1:]
                if not re.fullmatch(r"objects/(?:[0-9a-f]{2}/[0-9a-f]{38}|pack/pack-[0-9a-f]{40}\.(?:idx|pack|rev))", obj):
                    raise ValueError("Unexpected Git object path")
                target = root / ".git" / obj
                target.parent.mkdir(exist_ok=True)
                with target.open("xb") as output:
                    output.write(files.read(item))
            (root / ".git/shallow").write_text(sha + "\n")
            git("update-ref", "refs/heads/main", sha)
            git("fsck", "--connectivity-only", "--no-dangling")
            git("read-tree", "HEAD")
            git("checkout-index", "-a")
            revisions[name] = sha
    return revisions


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    bundle = directory / "inputs.zip"
    subprocess.run(["curl", "-qfsS", "--noproxy", "*", "--max-time", "125",
                    "--max-filesize", str(64 * 1024 * 1024), "-X", "POST",
                    "http://127.0.0.1:18181/inputs", "-o", bundle], check=True)
    tips = checkout(bundle, directory)
    bundle.unlink()
    print("Fetched " + ", ".join(f"{k}/main {v[:12]}" for k, v in tips.items()))
