"""Materialize the approved preview inputs in a disposable Linux guest directory."""
from pathlib import Path
import os
import re
import subprocess
import sys
import zipfile


def checkout(bundle, destination, content):
    repos = {"website": "main", "website-content": content}
    revisions = {}
    with zipfile.ZipFile(bundle) as files:
        if sum(f.file_size for f in files.infolist()) > 64 * 1024 * 1024:
            raise ValueError("Preview repositories exceed the transfer limit")
        for name, branch in repos.items():
            if branch not in ("main", "preview") or files.read(f"{name}/branch") != branch.encode():
                raise ValueError("Unexpected preview source branch")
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

            git("init", "-q", "--template=", "-b", branch)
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
            git("update-ref", f"refs/heads/{branch}", sha)
            git("fsck", "--connectivity-only", "--no-dangling")
            git("read-tree", "HEAD")
            git("checkout-index", "-a")
            revisions[name] = sha
        if "website-content/review" in files.namelist():
            data = files.read("website-content/review")
            if content != "preview" or len(data) > 512:
                raise ValueError("Unexpected content review")
            (destination / "review.json").write_bytes(data)
    return revisions


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    content = sys.argv[2]
    if content not in ("preview", "main"):
        sys.exit("Unknown preview mode")
    endpoint = "inputs-preview" if content == "preview" else "inputs"
    bundle = directory / "inputs.zip"
    subprocess.run(["curl", "-qfsS", "--noproxy", "*", "--max-time", "125",
                    "--max-filesize", str(64 * 1024 * 1024), "-X", "POST",
                    f"http://127.0.0.1:18181/{endpoint}", "-o", bundle], check=True)
    tips = checkout(bundle, directory, content)
    bundle.unlink()
    print(f"Fetched website/main {tips['website'][:12]}, website-content/{content} {tips['website-content'][:12]}")
