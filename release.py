"""Configure QGIS publication links and build a ZIP from the exact source files."""
import argparse
import configparser
from pathlib import Path
import re
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
PLUGIN = ROOT / "qgis_addressx"
FILES = (
    "__init__.py", "api.py", "plugin.py", "icon.svg", "metadata.txt", "LICENSE", "NOTICE.md", "README.md",
)


def public_https(value):
    try:
        parts = urlsplit(value)
        valid = parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
        valid = valid and "." in parts.hostname and parts.hostname not in ("example.com", "example.org")
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError("Use the real public HTTPS URL.")
    return value


def configure(args):
    links = {"repository": args.repository, "tracker": args.tracker,
             "homepage": args.homepage or args.repository.rstrip("/") + "#readme"}
    file = PLUGIN / "metadata.txt"
    metadata = file.read_text(encoding="utf-8")
    for key, value in links.items():
        metadata, count = re.subn(rf"^{key}=.*$", lambda _: f"{key}={value}", metadata, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Expected one '{key}' field.")
    file.write_text(metadata, encoding="utf-8")
    print("Publication links updated. Verify them without signing in and commit the source before building.")


def build(args):
    metadata = configparser.ConfigParser(interpolation=None)
    metadata.read(PLUGIN / "metadata.txt", encoding="utf-8")
    fields = metadata["general"]
    for field in ("name", "description", "about", "version", "qgisMinimumVersion", "author", "email", "license"):
        if not fields.get(field):
            raise ValueError(f"Missing metadata: {field}")
    if not args.local_preview:
        for field in ("repository", "tracker", "homepage"):
            public_https(fields.get(field, ""))
    version = fields["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected a numeric major.minor.patch version.")
    output = args.output or ROOT.parent / (
        f"AddressX-for-QGIS-{version}{'-local-test' if args.local_preview else ''}.zip"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for filename in FILES:
            archive.write(PLUGIN / filename, f"{PLUGIN.name}/{filename}")
    with ZipFile(output) as archive:
        if archive.testzip() is not None or any(
            archive.read(f"{PLUGIN.name}/{name}") != (PLUGIN / name).read_bytes() for name in FILES
        ):
            raise ValueError("ZIP verification failed.")
    if output.stat().st_size > 25_000_000:
        raise ValueError("The ZIP exceeds 25 MB.")
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    settings = commands.add_parser("configure", help="Write verified public metadata links")
    settings.add_argument("--repository", required=True, type=public_https)
    settings.add_argument("--tracker", required=True, type=public_https)
    settings.add_argument("--homepage", type=public_https, help="Defaults to the repository README")
    settings.set_defaults(run=configure)
    package = commands.add_parser("build", help="Build and validate the submission ZIP")
    package.add_argument("--local-preview", action="store_true", help="Allow missing publication URLs for local testing")
    package.add_argument("--output", type=Path)
    package.set_defaults(run=build)
    options = parser.parse_args()
    try:
        options.run(options)
    except (OSError, ValueError, argparse.ArgumentTypeError) as error:
        parser.exit(1, f"Release check failed: {error}\n")
