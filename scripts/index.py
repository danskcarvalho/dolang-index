"""The index of packages for do: decides the pull requests and keeps the search lists.

    python3 scripts/index.py requests    every open pull request, oldest first
    python3 scripts/index.py weekly      marks packages whose repository is gone, rebuilds the search lists

Standard library only. A pull request is never merged and nothing of it is ever run: its one file is read as data,
checked against the package's repository, and written anew by this script. So whatever else a request holds cannot
get in.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent

MAX_NAMES = 20
"""How many names, of packages and components, one account may have."""

MAX_LENGTH = 40
"""The longest name."""

MAX_ABOUT = 200
"""The longest description."""

MAX_KEYWORDS = 10
"""How many keywords a package may have."""

MAX_ENTRY = 10_000
"""The largest file, in bytes, that is read as an entry."""

PATIENCE = timedelta(days=3)
"""How long a request is tried again that GitHub gives no answer about."""

DEVICES = {"con", "prn", "aux", "nul"} | {f"{port}{digit}" for port in ("com", "lpt") for digit in range(10)}
"""Names Windows cannot use for files."""

RESERVED = DEVICES | set((Path(__file__).parent / "reserved.txt").read_text().split())
"""Names nobody can have: these, the words of the language and its own components."""

FULL_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?/[a-z0-9._-]{1,100}")
VERSION_TAG = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


class Refused(Exception):
    """A pull request that breaks a rule; the message says which, for its author."""


class Unavailable(Exception):
    """GitHub gave no usable answer. Nothing is decided, and the next run tries again."""


def quoted(text: object) -> str:
    """`text` from a request in a comment: short, in one line, and as code, so that it mentions nobody."""
    plain = "".join(char if char.isprintable() and char != "`" else " " for char in str(text))
    return f"`{plain[:80]}`"


# --- Entries ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """A package in the index."""

    name: str
    full_name: str
    """What it is called in `package.toml` and `package.lock`, for ever: its first repository."""
    repo: str
    """Where it is now."""
    owner_id: int
    """The GitHub account that may change this entry."""
    components: tuple[str, ...]
    about: str = ""
    keywords: tuple[str, ...] = ()
    next_owner_id: int | None = None
    """The account that may take the entry over, with a request of its own."""
    repo_id: int | None = None
    """The repository that was checked; written by this script only."""
    gone: bool = False
    """Whether the repository was gone at the last look; written by this script only."""

    @property
    def path(self) -> str:
        """Its file."""
        return path_of(self.name)

    @property
    def repository_files(self) -> set[str]:
        """The files that name this package for its full name and for its present repository."""
        return {f"repositories/{repo.replace('/', '~')}.txt" for repo in (self.full_name, self.repo)}

    @property
    def names(self) -> set[str]:
        """The names it takes."""
        return {self.name, *self.components}

    def to_toml(self) -> str:
        """The text of its file, always written in the same way."""
        fields: list[tuple[str, Any]] = [
            ("name", self.name),
            ("full_name", self.full_name),
            ("repo", self.repo),
            ("owner_id", self.owner_id),
            ("next_owner_id", self.next_owner_id),
            ("components", list(self.components)),
            ("about", self.about or None),
            ("keywords", list(self.keywords) or None),
            ("repo_id", self.repo_id),
            ("gone", self.gone or None),
        ]
        # JSON writes these values as TOML does, but for the character after the printable ones of ASCII.
        write = lambda value: json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
        return "".join(f"{key} = {write(value)}\n" for key, value in fields if value is not None)


def path_of(name: str) -> str:
    """The file of the package `name`."""
    return f"packages/{name[:2]}/{name}.toml"


def check_name(name: str) -> None:
    """Refuses a name that no package or component can have."""
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise Refused(f"{quoted(name)} is not snake_case: a lower-case letter, then lower-case letters, digits and `_`.")
    if not 2 <= len(name) <= MAX_LENGTH:
        raise Refused(f"{quoted(name)} must have 2 to {MAX_LENGTH} characters.")
    if any(re.fullmatch(r"v[0-9]+", word) for word in name.split("_")[1:]):
        raise Refused(f"{quoted(name)} has a part that reads like a version.")
    if name in RESERVED:
        raise Refused(f"{quoted(name)} is reserved.")


def check_text(what: str, text: str, longest: int) -> None:
    """Refuses a text that is too long or is not one plain line."""
    if len(text) > longest:
        raise Refused(f"`{what}` is longer than {longest} characters.")
    if not text.isprintable():
        raise Refused(f"`{what}` must be one line of plain text.")


def parse_entry(text: str) -> Entry:
    """The entry with the text `text`, checked for its form. What only this script writes is left out of it."""
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError) as error:  # a number of thousands of digits is a ValueError
        raise Refused(f"The file is no TOML: {quoted(error)}.") from None
    kinds = {
        "name": str, "full_name": str, "repo": str, "owner_id": int, "next_owner_id": int, "components": list,
        "about": str, "keywords": list, "repo_id": int, "gone": bool,
    }  # fmt: skip
    for key, value in data.items():
        if key not in kinds:
            raise Refused(f"{quoted(key)} is no field of an entry.")
        if type(value) is not kinds[key] or (type(value) is list and not all(type(item) is str for item in value)):
            raise Refused(f"`{key}` has the wrong type.")
    for key in ("name", "full_name", "repo", "owner_id", "components"):
        if key not in data:
            raise Refused(f"`{key}` is missing.")
    components = tuple(sorted(data["components"]))
    keywords = tuple(data.get("keywords", []))
    if not components or len(set(components)) != len(components):
        raise Refused("`components` must name each component of the package once.")
    for name in (data["name"], *components):
        check_name(name)
    for key in ("full_name", "repo"):
        if not is_full_name(data[key]):
            raise Refused(f"`{key}` must be `owner/repo` in lower case.")
    for key in ("owner_id", "next_owner_id"):
        if not 0 < data.get(key, 1) < 2**63:
            raise Refused(f"`{key}` must be the number of a GitHub account.")
    check_text("about", data.get("about", ""), MAX_ABOUT)
    if len(keywords) > MAX_KEYWORDS:
        raise Refused(f"`keywords` has more than {MAX_KEYWORDS}.")
    for keyword in keywords:
        check_text("keywords", keyword, MAX_LENGTH)
    return Entry(
        name=data["name"], full_name=data["full_name"], repo=data["repo"], owner_id=data["owner_id"],
        components=components, about=data.get("about", ""), keywords=keywords, next_owner_id=data.get("next_owner_id"),
    )  # fmt: skip


def is_full_name(text: str) -> bool:
    """Whether `text` is `owner/repo` as `dolang` writes it."""
    match = FULL_NAME.fullmatch(text)
    return bool(match) and "--" not in text.split("/")[0] and text.split("/")[1].strip(".") != "" and not text.endswith(".git")


def read_entries(root: Path) -> dict[str, Entry]:
    """Every entry of the index, by name."""
    entries = {}
    for path in sorted(root.glob("packages/*/*.toml")):
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
        entry = replace(parse_entry(text), repo_id=data.get("repo_id"), gone=data.get("gone", False))
        if path.relative_to(root).as_posix() != entry.path:
            raise SystemExit(f"{path}: this is the entry of {entry.name}")
        entries[entry.name] = entry
    return entries


# --- Names --------------------------------------------------------------------------------------------------------


def is_similar(one: str, other: str) -> bool:
    """Whether one name could be taken for the other: they differ in `_` only, in one character, or in
    two that changed places."""
    one, other = one.replace("_", ""), other.replace("_", "")
    if one == other:
        return True
    if min(len(one), len(other)) < 5 or abs(len(one) - len(other)) > 1:
        return False
    if len(one) > len(other):
        one, other = other, one
    same = next((at for at, (a, b) in enumerate(zip(one, other)) if a != b), len(one))
    if len(one) == len(other) and one[same + 2 :] == other[same + 2 :] and one[same : same + 2] == other[same : same + 2][::-1]:
        return True
    rest = same + 1 if len(one) == len(other) else same
    return one[rest:] == other[same + 1 :]


def check_names(entry: Entry, old: Entry | None, entries: dict[str, Entry]) -> None:
    """Refuses names of `entry`, new ones compared to `old`, that are taken, too similar or too many."""
    for other in entries.values():
        if other.name == entry.name:
            continue
        for name in sorted(entry.names - (old.names if old else set())):
            if name in other.names:
                raise Refused(f"{quoted(name)} is taken: {quoted(other.name)} ({quoted(other.full_name)}) has that name.")
            if other.owner_id == entry.owner_id:
                continue
            for taken in sorted(other.names):
                if is_similar(name, taken):
                    raise Refused(f"{quoted(name)} is too similar to {quoted(taken)} of {quoted(other.full_name)}.")
        if entry.full_name in (other.full_name, other.repo) or entry.repo in (other.full_name, other.repo):
            raise Refused(f"That repository is the package {quoted(other.name)}.")
    others = (other.names for other in entries.values() if other.owner_id == entry.owner_id and other.name != entry.name)
    count = len(entry.names.union(*others))
    if count > MAX_NAMES and (old is None or old.owner_id != entry.owner_id or not entry.names <= old.names):
        raise Refused(f"An account may have {MAX_NAMES} names of packages and components; this would make {count}.")


# --- GitHub -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """An open pull request."""

    number: int
    author: str
    author_id: int
    head: str
    """Its last commit: everything that is read is read at this one."""
    base: str
    """The commit of the index it is compared with."""
    made: datetime | None = None
    """When it was opened."""
    is_draft: bool = False
    is_own: bool = False
    """Whether it comes from a branch of the index itself, which only its maintainers can push to. They cannot fork
    it, so their packages come this way too, and so does work on these scripts."""


@dataclass(frozen=True)
class Change:
    """A file that a pull request changes."""

    path: str
    status: str
    """`added`, `modified`, `removed`, `renamed` …, as GitHub says it."""


@dataclass(frozen=True)
class Repository:
    """The repository of a package."""

    id: int
    full_name: str
    owner_id: int
    branch: str


class GitHub:
    """What is asked of GitHub. The tests have one of their own."""

    def __init__(self, index: str, token: str) -> None:
        self.index = index
        self.token = token

    def call(self, path: str, method: str = "GET", body: object = None, raw: bool = False) -> Any:
        """The answer to a call of the API; `None` when there is no such thing."""
        request = urllib.request.Request(
            f"https://api.github.com/{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "dolang-index",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                content = answer.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise Unavailable(f"{method} {path}: {error.code}") from None
        except (OSError, ValueError) as error:
            raise Unavailable(f"{method} {path}: {error}") from None
        if raw:
            return content
        try:
            return json.loads(content) if content else {}
        except ValueError:
            raise Unavailable(f"{method} {path}: the answer is no JSON") from None

    def requests(self) -> list[Request]:
        """The open pull requests against the main branch, oldest first."""
        found: list[Request] = []
        for page in range(1, 100):
            pulls = self.call(f"repos/{self.index}/pulls?state=open&sort=created&direction=asc&per_page=100&page={page}")
            for pull in pulls or []:
                if pull["base"]["ref"] != pull["base"]["repo"]["default_branch"] or pull["user"] is None:
                    continue
                home = pull["head"]["repo"]
                found.append(
                    Request(
                        number=pull["number"], author=pull["user"]["login"], author_id=pull["user"]["id"],
                        head=pull["head"]["sha"], base=pull["base"]["sha"], made=datetime.fromisoformat(pull["created_at"]),
                        is_draft=pull["draft"],
                        is_own=home is not None and home["id"] == pull["base"]["repo"]["id"],
                    )  # fmt: skip
                )
            if len(pulls or []) < 100:
                break
        return sorted(found, key=lambda request: request.number)

    def changes(self, request: Request) -> list[Change]:
        """The files `request` changes, compared at fixed commits."""
        compared = self.call(f"repos/{self.index}/compare/{request.base}...{request.head}")
        if compared is None:
            raise Unavailable(f"the commits of request {request.number}")
        return [Change(file["filename"], file["status"]) for file in compared.get("files", [])]

    def text(self, repo: str, path: str, commit: str) -> str | None:
        """The file `path` of `repo` at `commit`; `None` when there is none."""
        where = f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(commit, safe='')}"
        about = self.call(where)
        if about is None:
            return None
        if not isinstance(about, dict) or about.get("type") != "file" or about.get("size", 0) > MAX_ENTRY * 10:
            raise Refused(f"{quoted(path)} in {quoted(repo)} is no small file.")
        content = self.call(where, raw=True)
        try:
            return None if content is None else content.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(f"{quoted(path)} in {quoted(repo)} is no text.") from None

    def repository(self, repo: str) -> Repository | None:
        """The repository `repo`; `None` when there is none that everybody can read."""
        about = self.call(f"repos/{repo}")
        if about is None or about["private"]:
            return None
        return Repository(about["id"], about["full_name"].lower(), about["owner"]["id"], about["default_branch"])

    def has_version(self, repo: str) -> bool:
        """Whether `repo` has a tag that is a version."""
        for page in range(1, 11):
            tags = self.call(f"repos/{repo}/tags?per_page=100&page={page}") or []
            if any(VERSION_TAG.fullmatch(tag["name"]) for tag in tags):
                return True
            if len(tags) < 100:
                break
        return False

    def close(self, request: Request, text: str) -> None:
        """Closes `request` with the comment `text`."""
        self.call(f"repos/{self.index}/issues/{request.number}/comments", "POST", {"body": text})
        self.call(f"repos/{self.index}/pulls/{request.number}", "PATCH", {"state": "closed"})


# --- The decision -------------------------------------------------------------------------------------------------


def decide(request: Request, entries: dict[str, Entry], github: GitHub) -> Entry:
    """The entry that `request` adds or changes, when it follows every rule."""
    changes = github.changes(request)
    if len(changes) != 1 or changes[0].status not in ("added", "modified"):
        raise Refused("A request adds or changes exactly one file, `packages/<first two characters>/<name>.toml`.")
    path = changes[0].path
    match = re.fullmatch(r"packages/[a-z0-9_]{2}/([a-z0-9_]+)\.toml", path)
    if not match or path_of(match[1]) != path:
        raise Refused(f"{quoted(path)} is not where an entry is: `packages/<first two characters>/<name>.toml`.")
    text = github.text(github.index, path, request.head)
    if text is None or len(text.encode()) > MAX_ENTRY:
        raise Refused(f"{quoted(path)} is no small file.")
    entry = parse_entry(text)
    if entry.path != path:
        raise Refused(f"The entry of {quoted(entry.name)} belongs in `{entry.path}`.")

    old = entries.get(entry.name)
    if old is None:
        if entry.owner_id != request.author_id:
            raise Refused(f"`owner_id` must be your own account, {request.author_id}.")
        if entry.full_name != entry.repo:
            raise Refused("`full_name` must be the same as `repo` in a new entry.")
    else:
        if request.author_id not in (old.owner_id, old.next_owner_id):
            raise Refused(f"{quoted(entry.name)} is taken: it is {quoted(old.full_name)}, and only its owner can change it.")
        if entry.full_name != old.full_name:
            raise Refused(f"`full_name` can never change: projects know the package as {quoted(old.full_name)}.")
        if entry.owner_id != old.owner_id and not entry.owner_id == request.author_id == old.next_owner_id:
            raise Refused(
                "An entry changes hands in two steps: its owner sets `next_owner_id`, and then that account makes a "
                "request that sets `owner_id` to itself."
            )
        if request.author_id != old.owner_id and entry.owner_id == old.owner_id:
            raise Refused("You can take this entry over, by setting `owner_id` to your account, but not change it before.")
        if entry.owner_id != old.owner_id:
            entry = replace(entry, next_owner_id=None)
    check_names(entry, old, entries)
    repository = check_repository(entry, request, github)
    return replace(entry, repo_id=repository.id)


def check_repository(entry: Entry, request: Request, github: GitHub) -> Repository:
    """Checks that the repository of `entry` is the package it describes, and that the author may speak for it."""
    repository = github.repository(entry.repo)
    if repository is None:
        raise Refused(f"There is no public repository {quoted(entry.repo)}.")
    if repository.full_name != entry.repo:
        raise Refused(f"{quoted(entry.repo)} is now {quoted(repository.full_name)}: use that as `repo`.")
    text = github.text(entry.repo, "package.toml", repository.branch)
    if text is None:
        raise Refused(f"{quoted(entry.repo)} has no `package.toml` in its default branch.")
    try:
        package = tomllib.loads(text)
    except (ValueError, RecursionError) as error:  # a number of thousands of digits is a ValueError
        raise Refused(f"`package.toml` of {quoted(entry.repo)} is no TOML: {quoted(error)}.") from None
    owners = package.get("owners", [])
    owners = [owner.lower() for owner in owners if isinstance(owner, str)] if isinstance(owners, list) else []
    if repository.owner_id != request.author_id and request.author.lower() not in owners:
        raise Refused(
            f"You are not the owner of {quoted(entry.repo)}. For one of an organization, `owners` in its `package.toml` "
            "must name your account."
        )
    components = package.get("components", {})
    described = {
        "name": package.get("index", local_name(entry.repo)),
        "components": tuple(sorted(components)) if isinstance(components, dict) else (),
        "about": package.get("about", ""),
        "keywords": tuple(package.get("keywords", [])) if isinstance(package.get("keywords", []), list) else (),
    }
    for key, value in described.items():
        if getattr(entry, key) != value:
            where = "index" if key == "name" else key
            raise Refused(f"`{key}` is not what `package.toml` of {quoted(entry.repo)} says: `{where}` there is {quoted(shown(value))}.")
    if not github.has_version(entry.repo):
        raise Refused(f"{quoted(entry.repo)} has no version yet: a tag such as `v1.0.0`.")
    return repository


def shown(value: object) -> str:
    """A value of `package.toml` in a message."""
    return ", ".join(map(str, value)) if isinstance(value, tuple) else str(value)


def local_name(repo: str) -> str:
    """The name of a package whose `package.toml` has no `index`, as `dolang` makes it from its repository."""
    return re.sub("[-.]", "_", repo.split("/")[1].removesuffix("-dopackage"))


# --- Search lists -------------------------------------------------------------------------------------------------


def words_of(entry: Entry) -> set[str]:
    """The words under which `entry` is found: of its name, its components, its keywords and its description."""
    text = " ".join([entry.name, *entry.components, *entry.keywords, entry.about]).lower()
    return {word for word in re.findall(r"[a-z0-9]+", text) if len(word) >= 2}


def search_lists(entries: Iterable[Entry]) -> dict[str, str]:
    """The search lists, by their files: a line for each word of each package, sorted by its bytes."""
    lines: dict[str, set[str]] = {}
    for entry in entries:
        if entry.gone:
            continue
        for word in words_of(entry):
            line = f"{word}\t{entry.name}\t{entry.full_name}\t{entry.about}\n"
            lines.setdefault(f"search/{word[:2]}.tsv", set()).add(line)
    return {path: "".join(sorted(found, key=str.encode)) for path, found in lines.items()}


def write_index(root: Path, entries: dict[str, Entry]) -> None:
    """Writes every entry, search list and repository that is not there as it should be, and takes away the others."""
    files = {entry.path: entry.to_toml() for entry in entries.values()} | search_lists(entries.values())
    files |= {file: f"{entry.name}\n" for entry in entries.values() for file in entry.repository_files}
    for path in [*root.glob("search/*.tsv"), *root.glob("repositories/*.txt")]:
        if path.relative_to(root).as_posix() not in files:
            path.unlink()
    for name, text in files.items():
        path = root / name
        if not path.exists() or path.read_bytes() != text.encode():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())


# --- Runs ---------------------------------------------------------------------------------------------------------


def save(root: Path, message: str) -> None:
    """Commits and pushes what was written, if anything changed."""
    git = ["git", "-C", str(root), "-c", "user.name=dolang-index", "-c", "user.email=dolang-index@localhost"]
    subprocess.run([*git, "add", "--all", "--", "packages", "search", "repositories"], check=True)
    if subprocess.run([*git, "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run([*git, "commit", "--quiet", "-m", message], check=True)
    subprocess.run([*git, "push", "--quiet"], check=True)


@dataclass
class Run:
    """A run over the index at `root`."""

    root: Path
    github: GitHub
    save: Any = field(default=save)

    def requests(self) -> int:
        """Decides every open pull request, one at a time. Returns how many could not be decided."""
        undecided = 0
        for request in self.github.requests():
            if request.is_draft:
                continue
            try:
                if request.is_own and any(not change.path.startswith("packages/") for change in self.github.changes(request)):
                    print(f"request {request.number}: left to the maintainers")
                    continue
                entries = read_entries(self.root)
                try:
                    entry = decide(request, entries, self.github)
                except Refused as refused:
                    self.github.close(request, f"This request cannot be accepted. {refused}\n\nOpen a new one when it is put right.")
                    print(f"request {request.number}: refused")
                    continue
                is_new = entry.name not in entries
                write_index(self.root, entries | {entry.name: entry})
                self.save(self.root, f"{'Add' if is_new else 'Change'} {entry.name} (request {request.number})")
                how = f"`dolang install {entry.name}` works in a few minutes." if is_new else "The change is in the index."
                self.github.close(request, f"Done. {how} (The index writes each entry itself, so this request is closed and not merged.)")
                print(f"request {request.number}: {entry.name}")
            except (Unavailable, subprocess.CalledProcessError) as error:
                print(f"request {request.number}: not decided, {error}", file=sys.stderr)
                undecided += 1
                if request.made and not request.is_own and datetime.now(UTC) - request.made > PATIENCE:
                    with contextlib.suppress(Unavailable):
                        self.github.close(request, "GitHub gave no usable answer about this request for days. Open a new one to try again.")
            # Whatever else goes wrong with one request, the others behind it get their turn, and this one does not come
            # back for ever.
            except Exception as error:  # noqa: BLE001
                print(f"request {request.number}: failed, {type(error).__name__}: {error}", file=sys.stderr)
                undecided += 1
                if not request.is_own:
                    with contextlib.suppress(Unavailable):
                        self.github.close(request, "This request could not be read, so it cannot be accepted.")
        return undecided

    def weekly(self) -> int:
        """Marks the packages whose repository is gone or another one, and writes all lists anew. Returns how many
        repositories could not be asked."""
        entries, unknown = read_entries(self.root), 0
        for entry in list(entries.values()):
            try:
                found = self.github.repository(entry.repo)
            except Unavailable as error:
                print(f"{entry.name}: {error}", file=sys.stderr)
                unknown += 1
                continue
            entries[entry.name] = replace(entry, gone=found is None or found.id != entry.repo_id)
        write_index(self.root, entries)
        self.save(self.root, "Weekly look at the repositories")
        return unknown


def main() -> int:
    """Runs what the command line asks for."""
    run = Run(ROOT, GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]))
    jobs = {"requests": run.requests, "weekly": run.weekly}
    if len(sys.argv) != 2 or sys.argv[1] not in jobs:
        print(__doc__, file=sys.stderr)
        return 2
    return 1 if jobs[sys.argv[1]]() else 0


if __name__ == "__main__":
    sys.exit(main())
