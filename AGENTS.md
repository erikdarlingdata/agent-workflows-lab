# agent-workflows-lab: rules for agents

- This repository holds only the runnable lab for the agent workflows module of course 2. The lab is workflow components, the wiring for each workflow engine, setup and cleanup SQL, and the files that install an engine.
- The module text lives in a private repository. Never copy course text here.
- The repository is public and is the student download. Never commit host names, IP addresses, credentials, or names or numbers from anyone's real system. `CONTRIBUTING.md` has the full list and the check to run before each commit.
- A component under `components/` never imports or names a workflow engine. The wiring for an engine goes under `engines/<engine>/`.
- Credentials stay in the workflow engine's own store, which is outside the repository or gitignored. Check every workflow export for keys and tokens before you commit it.
- Work on a branch, never on `main`. Stage only the files you changed. Changes reach `main` through a pull request, and never by a push. A pull request merges when its own CI is green, it has at least one review that counts, and the latest verdict of every reviewer who reviewed it says merge and names its current head. The owner, his session for this repository, or a field contributor he has asked to merge it may merge it.
- T-SQL follows the style guide in `CLAUDE.md`.
