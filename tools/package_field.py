"""Build an offline field handoff from a committed AMR source tree."""
import argparse
from datetime import date
import io
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import zipfile


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = PurePosixPath("console/field/packaging")
SUPPORT = {"README.md", "site-config.example.json", "requirements-field-optional.txt"}


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def build(output, ref, replace):
    output = output.resolve()
    archive = output.with_name(output.name + ".zip")
    if not replace and (output.exists() or archive.exists()):
        raise FileExistsError("Output exists. Choose a new name or use --replace after approval.")
    if output == ROOT or ROOT in output.parents:
        raise ValueError("Choose a delivery directory outside the source checkout.")
    commit = git("rev-parse", "--verify", ref + "^{commit}").decode().strip()
    snapshot = git("archive", commit, "console/app.py", "console/common", "console/field", "dispatch_core")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".field-package-", dir=output.parent) as work:
        work = Path(work)
        staged = work / output.name
        staged.mkdir()
        with tarfile.open(fileobj=io.BytesIO(snapshot)) as tree:
            for member in tree:
                path = PurePosixPath(member.name)
                if not member.isfile() or path.is_absolute() or ".." in path.parts:
                    continue
                if path == PurePosixPath("console/field/site_fixture.py"):
                    continue
                if TEMPLATE in path.parents:
                    if path.name not in SUPPORT:
                        continue
                    path = PurePosixPath(path.name)
                destination = staged.joinpath(*path.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with tree.extractfile(member) as source, destination.open("wb") as target:
                    shutil.copyfileobj(source, target)
        if not (staged / "README.md").is_file():
            raise ValueError("Source commit does not include the field packaging template.")
        (staged / "VERSION.txt").write_text(
            f"Source ref: {ref}\nCommit: {commit}\nGenerated: {date.today().isoformat()}\n", encoding="utf-8")
        staged_zip = work / archive.name
        with zipfile.ZipFile(staged_zip, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
            for file in sorted(staged.rglob("*")):
                if file.is_file():
                    zipped.write(file, file.relative_to(work).as_posix())
        previous = []
        published = []
        try:
            for target in (output, archive):
                if target.exists():
                    saved = work / (".previous-" + target.name)
                    target.replace(saved)
                    previous.append((target, saved))
            for item, target in ((staged, output), (staged_zip, archive)):
                item.replace(target)
                published.append((item, target))
        except OSError:
            for item, target in reversed(published):
                target.replace(item)
            for target, saved in reversed(previous):
                saved.replace(target)
            raise
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--replace", action="store_true", help="replace the existing approved delivery")
    options = parser.parse_args()
    print(build(options.output, options.ref, options.replace))
