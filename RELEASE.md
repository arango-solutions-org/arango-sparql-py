# Releasing `arango-sparql-py` to PyPI

**Published on PyPI**: 0.2.0 (2026-09-21, a `workflow_dispatch` run with
`target: pypi`), 0.3.0 (2026-10-16, tag `v0.3.0`), 0.3.1 (2026-10-20, tag
`v0.3.1`), 0.4.0 (2026-10-21, tag `v0.4.0`), 0.4.1 (2026-10-23, tag
`v0.4.1`), 0.5.0 (2026-10-27, tag `v0.5.0`), 0.6.0 (2026-11-02, tag
`v0.6.0`), 0.6.1 (2026-11-03, tag `v0.6.1`), 0.6.2 (2026-11-04, tag
`v0.6.2`), 0.7.0 (2026-11-06, tag `v0.7.0`), 0.7.1 (2026-11-08, tag
`v0.7.1`), 0.7.2 (2026-11-10, tag `v0.7.2`), 0.8.0 (2026-11-16, tag
`v0.8.0`), 0.8.1 (2026-11-18, tag `v0.8.1`), 0.9.0 (2026-11-24, tag
`v0.9.0`), 0.10.0 (2026-12-01, tag `v0.10.0`), 0.11.0 (2026-12-02, tag
`v0.11.0`), 0.11.1 (2026-12-03, tag `v0.11.1`), 0.11.2 (2026-12-04, tag
`v0.11.2`), 0.11.3 (2026-12-04, tag `v0.11.3`), 0.12.0 (2026-12-07, tag
`v0.12.0`), 0.13.0 (2026-12-10, tag `v0.13.0`), 0.14.0 (2026-12-11, tag
`v0.14.0`), 0.15.0 (2026-12-22, tag `v0.15.0`), 0.16.0 (2026-12-25, tag
`v0.16.0`), 0.17.0 (2026-12-28, tag `v0.17.0`), 0.18.0 (2026-12-29, tag
`v0.18.0`), 0.19.0 (2026-12-31, tag `v0.19.0`) and 0.19.1 (2026-12-31, tag
`v0.19.1`). Later releases follow
"Cut a release" below, minus the one-time setup. The workflow that does the upload —
[`.github/workflows/publish.yml`](.github/workflows/publish.yml) — is **inert
until a `v*` tag is pushed**, and mirrors `arango-query-core`'s proven setup
(Trusted Publishing / OIDC, no API tokens).

## Prerequisite (blocker): repoint the `arango-query-core` dependency — ✅ DONE (#9)

**PyPI rejects any package whose `Requires-Dist` contains a direct URL** (a
`… @ git+https://…` reference). The `[nl]`/`[dense]` extras used to git-pin the
shared engine, which would have made this package unpublishable.

This is now resolved — PR #9 repointed both extras from `@ git+…@f2f3061` to the
published range (matching this repo's convention for its other published
dependency, `arangodb-schema-analyzer[...]` — whose band is declared only in
`pyproject.toml` and governed by the alignment invariant in
`docs/architecture/PRD.md` §12.1):

```toml
# core dependency (only an extra's through 0.16.0)
"arango-query-core>=0.3.4,<0.4.0"
# [dense] extra
"arango-query-core[dense]>=0.3.4,<0.4.0"
```

It is a core dependency because the translator imports it when it loads, so a
plain install needs it to translate anything
(`tests/test_packaging_smoke.py::test_a_plain_install_can_translate`).

The floor is 0.3.4, the first release whose search catalog lists a text by the
embedding made from it (`embedding.of`, PRD §6.9.5). The catalog itself, which the
schema analysis records, came in 0.3.3, and the WKT rules of the `geof:`
functions in 0.3.2. The floor must never drop below 0.2.3, the first
with `PostconditionViolation.soft` (PRD §7.3.1): on 0.2.0–0.2.2 a soft
postcondition silently fails closed.
`tests/nl2sparql/test_postconditions.py::test_the_declared_query_core_floor_ships_soft_postconditions`
fails if a declared floor drops below it.

`arango-query-core 0.2.0` is on PyPI and verified to contain
`nl/postconditions.py` (the merged `f2f3061` work) plus the `dense`/`nl` extras.
The repoint also required implementing seam 8 (`path_index`/`path_prompt_section`)
on both adapters as an opt-out, since `0.2.0`'s engine calls `path_index()`
unconditionally — see #9. `uv.lock` was regenerated and the goldens re-run green
(CC-9). **No remaining direct-URL dependencies**, so `twine`/upload will not be
rejected.

> If a git pin ever creeps back in, `publish.yml`'s `twine check` plus the
> upload step will fail fast — repoint before tagging.

## We publish from ArthurKeen — the Trusted-Publisher binding is repo-EXACT

We publish from **`ArthurKeen/arango-sparql-py`** (Arthur has no admin on the
arango-solutions-org org, which was called arango-solutions until 2026-10-13).
Development happens on `arango-solutions-org/arango-sparql-py`; a push to `origin`
goes to both repositories. `publish.yml`'s guard already matches ArthurKeen, so
the same tag is a clean no-op on arango-solutions-org.

> ⚠️ **A tag you cannot publish is a version number you have burned.** The
> Trusted-Publisher binding is `owner/repo/workflow/environment`-exact. The
> sister project `arango-schema-analyzer` has been unable to publish since its
> repo was *renamed*: PyPI's OIDC entry no longer matched the token's
> `repository`, and every tagged release fails with
> `invalid-publisher: valid token, but no corresponding publisher`
> (see that repo's `RELEASING.md`). So **register the publisher for the exact
> values below, and prove it on TestPyPI before tagging.**

### One-time setup (done for PyPI)

1. **PyPI** → *Your projects* → *Publishing* → **Add a pending publisher (GitHub)**:

   | Field | Value |
   |---|---|
   | PyPI Project Name | `arango-sparql-py` |
   | Owner | `ArthurKeen` |
   | Repository name | `arango-sparql-py` |
   | Workflow name | `publish.yml` |
   | Environment name | `pypi` |

2. **TestPyPI** (<https://test.pypi.org>) → add the same pending publisher, but
   Environment `testpypi`. This is what the dry run uploads to.
3. **GitHub** (ArthurKeen repo) → *Settings* → *Environments* → create `pypi`
   **and** `testpypi`. No secrets — OIDC only.

## Cut a release

1. Dependency repoint — ✅ already landed (#9); no direct-URL deps remain.
2. Build it locally to sanity-check: `python -m build && twine check --strict
   dist/*` — both must PASS.
3. Publishers and environments — ✅ registered on PyPI (above); needed again only
   if the repository, workflow or environment is renamed.
4. **Prove OIDC on TestPyPI FIRST — do not skip.** ArthurKeen repo → *Actions* →
   *Publish to PyPI* → *Run workflow* → `target: testpypi`. A green run that
   uploads to <https://test.pypi.org/project/arango-sparql-py/> confirms the
   publisher is registered and working. A red `invalid-publisher` here is the
   analyzer's trap — fix the PyPI entry and re-run; **no tag has been burned.**
5. Bump `[project].version` in `pyproject.toml` **and** `arango_sparql.__version__`
   (`tests/test_version_parity.py` keeps them equal), run `uv lock` so the
   package's own entry in `uv.lock` follows (0.3.0 missed it, fixed after in
   `fe7e9ae`), merge, then tag the merge commit and push the tag (dual-push sends
   it to both remotes; the workflow fires only on ArthurKeen, is skipped on
   arango-solutions-org):
   ```bash
   git tag -a v<version> -m "Release <version>" && git push origin v<version>
   ```
6. Verify: `pip install arango-sparql-py==<version>` in a clean venv, with no
   extras, and run `python -c "import arango_sparql.api"` there.
7. CDF pins this package **exactly** (`deploy/pins/arango-sparql-py.txt`, its
   CC-9): move that pin by a CDF PR and run CDF's engine-free suite and live
   golden gate on it.

## Notes

- `arango-sparql-py` now depends on the **published** `arango-query-core`
  (`>=0.3.4,<0.4.0`), so a future engine release within that band is picked up by
  a normal `uv lock` / reinstall — no more git-pin bumps for minor engine work.
- `arango-cypher-py` depends on the same published package with the same ceiling
  (`>=0.3.0,<0.4.0`). Raise the ceilings together. Its floor rises to 0.3.2 when it
  adopts the same geometry rules (WP-CY-GEO in
  `docs/architecture/search_extensions_plan.md`).
