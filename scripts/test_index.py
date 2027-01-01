"""Tests of the index's script: `python3 -m unittest discover scripts`. Nothing leaves this computer."""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import index
from index import Change, Entry, Refused, Repository, Request, Run, Unavailable

ANN, BOB = 1, 2
LOGINS = {ANN: "Ann", BOB: "Bob"}


@dataclass
class FakeGitHub(index.GitHub):
    """A GitHub in memory."""

    files: dict[tuple[str, str, str], str] = field(default_factory=dict)
    repositories: dict[str, Repository] = field(default_factory=dict)
    versions: set[str] = field(default_factory=set)
    open: list[Request] = field(default_factory=list)
    changed: dict[int, list[Change]] = field(default_factory=dict)
    closed: dict[int, str] = field(default_factory=dict)
    down: set[str] = field(default_factory=set)
    index: str = "me/index"

    def requests(self):
        return list(self.open)

    def changes(self, request):
        return self.changed[request.number]

    def text(self, repo, path, commit):
        return self.files.get((repo, path, commit))

    def repository(self, repo):
        if repo in self.down:
            raise Unavailable(repo)
        return self.repositories.get(repo)

    def has_version(self, repo):
        return repo in self.versions

    def close(self, request, text):
        self.closed[request.number] = text
        self.open.remove(request)


def entry(name: str, owner: int = ANN, **more) -> Entry:
    """An entry of `owner` with one component of its own name."""
    repo = f"{LOGINS[owner].lower()}/{name}"
    return replace(Entry(name, repo, repo, owner, (name,)), **more)


class Base(unittest.TestCase):
    """An empty index and an empty GitHub."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.github = FakeGitHub()
        self.messages: list[str] = []
        self.run_ = Run(self.root, self.github, save=lambda root, message: self.messages.append(message))

    def package(self, entry: Entry, toml: str | None = None, **more) -> Entry:
        """Makes the repository of `entry`, as its `package.toml` describes it."""
        number = len(self.github.repositories) + 100
        owner = self.github.repositories.get(entry.repo, None)
        repository = Repository(owner.id if owner else number, entry.repo, entry.owner_id, "main")
        self.github.repositories[entry.repo] = replace(repository, **more)
        self.github.versions.add(entry.repo)
        write = index.json.dumps
        text = f"index = {write(entry.name)}\nabout = {write(entry.about)}\nkeywords = {write(list(entry.keywords))}\n[components]\n"
        text += "".join(f'{name} = ["source"]\n' for name in entry.components)
        self.github.files[entry.repo, "package.toml", "main"] = text if toml is None else toml
        return entry

    def request(self, text: str, path: str, author: int = ANN, changes: list[Change] | None = None, **more) -> int:
        """Opens a request with the file `path`. Returns its number."""
        number = len(self.github.changed) + 1
        request = Request(number, LOGINS[author], author, f"head{number}", "base")
        self.github.open.append(replace(request, **more))
        self.github.changed[number] = [Change(path, "added")] if changes is None else changes
        self.github.files["me/index", path, f"head{number}"] = text
        return number

    def ask(self, entry: Entry, author: int = ANN, **more) -> str:
        """Runs a request for `entry`. Returns what its author is told."""
        number = self.request(entry.to_toml(), entry.path, author, **more)
        self.go()
        return self.github.closed.get(number, "")

    def go(self) -> int:
        """Runs over the requests without printing."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return self.run_.requests()

    def add(self, entry: Entry) -> Entry:
        """Adds `entry`, which follows every rule."""
        answer = self.ask(self.package(entry), entry.owner_id)
        self.assertIn("Done.", answer)
        return self.entries()[entry.name]

    def entries(self) -> dict[str, Entry]:
        """The index."""
        return index.read_entries(self.root)

    def refused(self, answer: str, expected: str) -> None:
        """Checks that a request was refused for `expected`."""
        self.assertIn("cannot be accepted", answer)
        self.assertIn(expected, answer)


class TestRequests(Base):
    """The rules for requests."""

    def test_a_package_is_added(self):
        answer = self.ask(self.package(entry("json", about="Reads JSON", keywords=("text",))))
        self.assertIn("`dolang install json` works", answer)
        self.assertEqual(self.messages, ["Add json (request 1)"])
        added = self.entries()["json"]
        self.assertEqual((added.full_name, added.repo_id, added.gone), ("ann/json", 100, False))
        self.assertEqual((self.root / "search/js.tsv").read_text(), "json\tjson\tann/json\tReads JSON\n")
        self.assertEqual({path.name for path in self.root.glob("search/*")}, {"js.tsv", "re.tsv", "te.tsv"})

    def test_only_one_file_of_the_right_kind(self):
        good = self.package(entry("json"))
        path = good.path
        for changes in (
            [],
            [Change(path, "added"), Change(".github/workflows/packages.yml", "modified")],
            [Change(path, "removed")],
            [Change(path, "renamed")],
            [Change(".github/workflows/packages.yml", "modified")],
            [Change("search/js.tsv", "modified")],
            [Change("packages/xx/json.toml", "added")],
            [Change("packages/js/../../x.toml", "added")],
            [Change("packages/js/json.toml/x", "added")],
        ):
            with self.subTest(changes):
                self.refused(self.ask(good, changes=changes), "")
                self.assertEqual(self.entries(), {})
                self.assertEqual(self.messages, [])
        number = self.request(good.to_toml(), "packages/js/jsonx.toml")
        self.go()
        self.refused(self.github.closed[number], "belongs in `packages/js/json.toml`")

    def test_what_a_file_may_hold(self):
        good = self.package(entry("json")).to_toml()
        for text, expected in (
            ("name = ", "no TOML"),
            (good.replace("owner_id = 1", f"owner_id = {'9' * 5000}"), "no TOML"),
            (good + "extra = 1\n", "`extra` is no field"),
            (good.replace("owner_id = 1", "owner_id = true"), "`owner_id` has the wrong type"),
            (good.replace("owner_id = 1", "owner_id = -1"), "`owner_id` must be the number"),
            (good.replace('["json"]', "[1]"), "`components` has the wrong type"),
            (good.replace('["json"]', "[]"), "`components` must name"),
            (good.replace('["json"]', '["json", "json"]'), "`components` must name"),
            (good.replace('repo = "ann/json"', 'repo = "ann/../x"'), "must be `owner/repo`"),
            (good + 'about = "a\\nb"\n', "one line of plain text"),
            (good + 'about = "a\\tb"\n', "one line of plain text"),
            (good + f'about = "{"x" * 201}"\n', "longer than 200"),
            (good + f"keywords = {['k'] * 11}\n", "more than 10"),
            (good + f"about = '{'x' * 20000}'\n", "no small file"),
        ):
            with self.subTest(expected):
                number = self.request(text, "packages/js/json.toml")
                self.go()
                self.refused(self.github.closed[number], expected)
        self.assertEqual(self.entries(), {})

    def test_names(self):
        for name in ("Json", "json-x", "x", "json_v2", "std", "match", "con", "n" * 41, "jsön", "json\n"):
            with self.subTest(name):
                with self.assertRaises(Refused):
                    index.check_name(name)
        for name in ("js", "json", "dev_tools", "v2_tools", "a_vx2"):
            index.check_name(name)

    def test_names_that_are_taken(self):
        self.add(entry("shapes", components=("shapes", "drawing")))
        for name in ("drawing", "shape", "shapess", "sh_apes", "shopes"):
            with self.subTest(name):
                self.refused(self.ask(self.package(entry(name, BOB)), BOB), "is taken" if name == "drawing" else "too similar")
        self.refused(self.ask(self.package(entry("figures", BOB, components=("shapes",))), BOB), "`shapes` is taken")
        self.add(entry("shapes_2d"))
        self.add(entry("shapess"))
        self.assertEqual(set(self.entries()), {"shapes", "shapes_2d", "shapess"})

    def test_similar_names(self):
        for one, other, expected in (
            ("parser", "parsers", True), ("parser", "aparser", True), ("parser", "pasrer", True), ("requests", "reqeusts", True), ("parser", "pasrre", False), ("parser", "purser", True),
            ("json", "jsonb", False), ("json", "js_on", True), ("parser", "parsing", False), ("parser", "parserxx", False),
        ):  # fmt: skip
            self.assertEqual(index.is_similar(one, other), expected, (one, other))
            self.assertEqual(index.is_similar(other, one), expected, (other, one))

    def test_only_the_owner_changes_an_entry(self):
        self.add(entry("json"))
        stolen = self.package(entry("json", BOB))
        self.refused(self.ask(stolen, BOB), "`json` is taken: it is `ann/json`")
        changed = self.package(entry("json", about="New", components=("json", "json_cli")))
        self.refused(self.ask(changed, BOB), "only its owner can change it")
        self.assertIn("The change is in the index", self.ask(changed))
        self.assertEqual(self.entries()["json"].components, ("json", "json_cli"))
        self.refused(self.ask(replace(changed, full_name="ann/other")), "`full_name` can never change")

    def test_a_repository_that_moves(self):
        self.add(entry("json"))
        moved = self.package(entry("json", repo="ann/json-lib"))
        self.assertIn("Done.", self.ask(moved))
        now = self.entries()["json"]
        self.assertEqual((now.full_name, now.repo), ("ann/json", "ann/json-lib"))
        found = {path.name: path.read_text() for path in self.root.glob("repositories/*")}
        self.assertEqual(found, {"ann~json.txt": "json\n", "ann~json-lib.txt": "json\n"})
        # Neither the old name nor the new one can be another package's.
        for repo in ("ann/json", "ann/json-lib"):
            other = self.package(entry("other", full_name=repo, repo=repo))
            self.refused(self.ask(other), "That repository is the package `json`")

    def test_an_entry_changes_hands_in_two_steps(self):
        self.add(entry("json"))
        given = entry("json", owner_id=BOB)
        self.refused(self.ask(given), "changes hands in two steps")
        self.refused(self.ask(given, BOB), "is taken")
        self.assertIn("Done.", self.ask(entry("json", next_owner_id=BOB)))
        self.refused(self.ask(entry("json", about="x"), BOB), "not change it before")
        self.github.repositories["ann/json"] = replace(self.github.repositories["ann/json"], owner_id=BOB)
        self.assertIn("Done.", self.ask(given, BOB))
        self.assertEqual((self.entries()["json"].owner_id, self.entries()["json"].next_owner_id), (BOB, None))
        self.refused(self.ask(entry("json"), ANN), "is taken")

    def test_who_may_speak_for_a_repository(self):
        foreign = self.package(entry("json", repo="bob/json", full_name="bob/json"), owner_id=BOB)
        self.refused(self.ask(foreign), "You are not the owner of `bob/json`")
        for owners, expected in (('["ann"]', "Done."), ('"ann"', "not the owner"), ("[1, {}]", "not the owner")):
            toml = f'index = "json"\nowners = {owners}\n[components]\njson = ["source"]\n'
            self.package(foreign, toml, owner_id=BOB)
            self.assertIn(expected, self.ask(foreign))

    def test_the_repository_is_the_package(self):
        good = entry("json", about="Reads JSON")
        self.refused(self.ask(good), "There is no public repository")
        self.refused(self.ask(self.package(good, full_name="ann/renamed")), "is now `ann/renamed`")
        for toml, expected in (
            ("index = ", "is no TOML"),
            (f"index = {'9' * 5000}", "is no TOML"),
            ("", "`components` is not what"),
            ('index = "other"\n[components]\njson = []\n', "`index` there is `other`"),
            ('about = "Other"\n[components]\njson = []\n', "`about` is not what"),
            ('about = "Reads JSON"\nkeywords = ["a"]\n[components]\njson = []\n', "`keywords` is not what"),
            ('about = "Reads JSON"\n[components]\njson = []\nx = []\n', "`components` there is `json, x`"),
            ('about = 1\nindex = {a = 1}\ncomponents = 2\nowners = 3\nkeywords = 4\n', "is not what"),
        ):
            with self.subTest(toml):
                self.refused(self.ask(self.package(good, toml)), expected)
        self.package(good)
        self.github.versions.clear()
        self.refused(self.ask(good), "has no version yet")
        del self.github.files["ann/json", "package.toml", "main"]
        self.refused(self.ask(good), "has no `package.toml`")

    def test_a_package_without_an_index_name(self):
        package = entry("do_json", repo="ann/do-json-dopackage", full_name="ann/do-json-dopackage")
        self.assertIn("Done.", self.ask(self.package(package, '[components]\ndo_json = ["source"]\n')))

    def test_how_many_names_an_account_may_have(self):
        names = [f"{letter}{letter}{letter}{letter}" for letter in "abcdefghijklmnopqrst"]
        self.add(entry(names[0], components=tuple(names[:19])))
        self.add(entry(names[19]))
        self.refused(self.ask(self.package(entry("uuuu"))), "this would make 21")
        self.add(entry("uuuu", BOB))
        # A change that takes no new name is still possible.
        self.assertIn("Done.", self.ask(self.package(entry(names[19], about="New"))))

    def test_requests_are_taken_in_turn(self):
        first, second = self.package(entry("json")), self.package(entry("json", BOB))
        one = self.request(first.to_toml(), first.path, ANN)
        two = self.request(second.to_toml(), second.path, BOB)
        self.go()
        self.assertIn("Done.", self.github.closed[one])
        self.refused(self.github.closed[two], "is taken")

    def test_one_bad_request_stops_no_other(self):
        bad = self.request("", "packages/js/json.toml")
        del self.github.changed[bad]
        down, good = self.package(entry("down")), self.package(entry("good"))
        self.github.down.add("ann/down")
        self.github.changed[99] = []
        waiting = self.request(down.to_toml(), down.path)
        done = self.request(good.to_toml(), good.path)
        self.assertEqual(self.go(), 2)
        self.assertIn("could not be read", self.github.closed[bad])
        self.assertNotIn(waiting, self.github.closed)
        old = self.request(down.to_toml(), down.path, made=datetime.now(UTC) - timedelta(days=4))
        self.go()
        self.assertNotIn(waiting, self.github.closed)
        self.assertIn("no usable answer", self.github.closed[old])
        own = self.request(down.to_toml(), down.path, made=datetime.now(UTC) - timedelta(days=4), is_own=True)
        self.go()
        self.assertNotIn(own, self.github.closed)
        self.assertIn("Done.", self.github.closed[done])
        self.github.down.clear()
        self.assertEqual(self.go(), 0)
        self.assertIn("Done.", self.github.closed[waiting])
        self.assertIn("Done.", self.github.closed[own])

    def test_requests_of_the_maintainers(self):
        package = self.package(entry("json"))
        self.assertIn("Done.", self.ask(package, is_own=True))
        script = self.request("", "scripts/index.py", is_own=True)
        draft = self.request(package.to_toml(), package.path, is_draft=True)
        self.go()
        self.assertTrue({script, draft}.isdisjoint(self.github.closed))

    def test_an_answer_mentions_nobody(self):
        answer = self.ask(entry("json"), changes=[Change("@everyone`\n# Title", "added")])
        self.assertIn("`@everyone  # Title`", answer)

    def test_what_only_the_script_writes(self):
        good = self.package(entry("json"))
        text = replace(good, repo_id=7, gone=True).to_toml()
        self.request(text, good.path)
        self.go()
        self.assertEqual((self.entries()["json"].repo_id, self.entries()["json"].gone), (100, False))


class TestLists(Base):
    """The search lists and the weekly job."""

    def test_a_rebuild_gives_the_same(self):
        self.add(entry("fast_json", about="Reads JSON, quickly", keywords=("parser",)))
        self.add(entry("json", BOB, about="Größe \"x\" \\ 1"))
        self.add(entry("text", components=("text", "text_lines")))
        self.assertIn("Done.", self.ask(self.package(entry("fast_json", about="Slow now"))))
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertFalse((self.root / "search/qu.tsv").exists(), "a list without lines is taken away")
        self.assertEqual(self.run_.weekly(), 0)
        for path in self.root.glob("search/*"):
            path.unlink()
        self.run_.weekly()
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        lines = (self.root / "search/js.tsv").read_text().splitlines()
        self.assertEqual([line.split("\t")[1] for line in lines], ["fast_json", "json"])

    def test_a_repository_that_is_gone(self):
        self.add(entry("json"))
        self.add(entry("text"))
        repository = self.github.repositories.pop("ann/json")
        self.github.down.add("ann/text")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_.weekly(), 1)
        self.assertEqual([entry.gone for entry in self.entries().values()], [True, False])
        self.assertFalse((self.root / "search/js.tsv").exists())
        # Somebody else's repository under the old name is not the package.
        self.github.down.clear()
        self.github.repositories["ann/json"] = replace(repository, id=999)
        self.run_.weekly()
        self.assertTrue(self.entries()["json"].gone)
        self.github.repositories["ann/json"] = repository
        self.run_.weekly()
        self.assertFalse(self.entries()["json"].gone)

    def test_entries_survive_being_written(self):
        full = entry("json", about='"\\ é', keywords=("a b",), next_owner_id=3, repo_id=4, gone=True)
        index.write_index(self.root, {"json": full})
        self.assertEqual(self.entries(), {"json": full})

    def test_save_pushes_one_commit(self):
        remote, clone = self.root / "remote.git", self.root / "clone"
        git = lambda *args: subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True).stdout
        git("init", "-q", "--bare", "-b", "main", remote)
        git("clone", "-q", remote, clone)
        (clone / "search").mkdir()
        index.write_index(clone, {"json": entry("json")})
        (clone / "stray.txt").write_text("not ours")
        git("-C", clone, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "first")
        git("-C", clone, "push", "-q", "-u", "origin", "HEAD:main")
        index.save(clone, "Add json")
        index.save(clone, "nothing new")
        self.assertEqual(git("-C", remote, "log", "--format=%s", "main").split("\n")[:2], ["Add json", "first"])
        self.assertEqual(git("-C", remote, "ls-tree", "-r", "--name-only", "main").split(), ["packages/js/json.toml", "repositories/ann~json.txt", "search/js.tsv"])


if __name__ == "__main__":
    unittest.main()
