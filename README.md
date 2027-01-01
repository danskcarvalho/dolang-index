# The index of packages for do

Short names for packages: with it, `dolang install json` finds the repository that `json` stands for, and
`dolang search` finds packages by their words. It holds no code and no versions. A package is a GitHub repository,
and its versions are its tags.

## Adding a package

`dolang publish` will do this for you. By hand, open a pull request that adds one file,
`packages/<first two characters>/<name>.toml`:

```toml
name = "json"
full_name = "ann/json"      # your repository, in lower case
repo = "ann/json"           # the same
owner_id = 12345            # your account's number: https://api.github.com/users/<you>
components = ["json"]       # what `[components]` of your package.toml names
about = "Reads and writes JSON"
keywords = ["text", "parser"]
```

Nobody has to approve it. A script answers, at the latest within the hour, and either adds the package or says what is wrong. It
writes the entry itself, so your request is closed and not merged in both cases.

What it checks:

- The request adds or changes one entry and nothing else.
- Names are snake_case with 2 to 40 characters, no part like `_v2`, and no word of the language. They are not taken,
  neither by a package nor by a component of one, and are not too similar to somebody else's: they differ in more
  than `_`, and from five characters on in more than one character, or two that changed places.
- The repository is public and yours, or its `package.toml` names you in `owners`. That file says the same as the
  entry, and there is a tag such as `v1.0.0`.
- An account has at most 20 names of packages and components.

## Changing one

A new version needs no change here. For another description, other components or a repository that moved, open a
request that changes the file; only the owner of the entry can. `full_name` stays as it is for ever, because projects
know the package by it.

To give a package to somebody else, set `next_owner_id` to their account. They then open a request that sets
`owner_id` to it.

Names are not given to somebody else when a repository disappears. Its package is marked as gone, and is found again
when the repository is back.

## What is where

| | |
|---|---|
| `packages/js/json.toml` | One file for each package |
| `search/js.tsv` | A line for each word that begins with `js` and each package it finds. Only the script writes these |
| `repositories/ann~json.txt` | The name of the package that is, or was first, in the repository `ann/json`. Only the script writes these |
| `scripts/index.py` | The script. `python3 -m unittest discover -s scripts` tests it |
| `.github/workflows/packages.yml` | Runs it for each request, twice an hour in case GitHub skipped one, and once a week to look for repositories that are gone |

## For the maintainer

GitHub blocks `pull_request_target` in public repositories unless their owner allows it. Without it requests still get
their answer, from the run twice an hour. To have it within a minute, make a policy in *Settings → Actions →
Policies*: active, for the workflow `.github/workflows/packages.yml`, with the events `pull_request_target`, `schedule`
and `workflow_dispatch`. The trigger is safe here, because the workflow never checks out or runs anything of a request.
