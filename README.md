<img src=https://user-images.githubusercontent.com/135344/219700265-0a9b152f-7285-4607-bbce-0c9aeddd520b.svg width=300>

This is a pytest plug-in which automatically selects and re-executes
only tests affected by recent changes. How is this possible in dynamic
language like Python and how reliable is it? Read here: [Determining
affected tests](https://testmon.org/blog/determining-affected-tests/)

## This fork: one shared database for every checkout

This fork stores many versions of each test's dependencies in a single SQLite database that
every clone, worktree, branch and agent on the machine can share. Records are reused wherever
they still match the source, regardless of branch, commit or path. See
[docs/shared-db.md](docs/shared-db.md) for setup (one line in conftest.py or the pytest config, plus `testmon-admin init`), behaviour, reports and
maintenance. `--tmnet` is not supported. Unlike upstream, installed packages are not part
of an environment's identity: a package change reuses the records, and a mismatch is the
user's to manage, with CI's full runs to catch it.

The database can also be PostgreSQL, shared by several machines: a main server and a
read-only copy on each machine (install `pytest-testmon[postgres]`, set
`shared_db = "pg-service:NAME"`). See [docs/shared-postgres.md](docs/shared-postgres.md).

## Quickstart

    pip install pytest-testmon

    # build the dependency database and save it to .testmondata
    pytest --testmon

    # change some of your code (with test coverage)

    # only run tests affected by recent changes
    pytest --testmon

To learn more about different options you can use with testmon, please
head to [testmon.org](https://testmon.org)

## Call for opensource projects: try testmon in CI with no effort or risk.

We would like to run testmon within your project, collect data and improve!
We'll prepare the PR for you and set everything up so that no tests are deselected initially.
You can start using the full functionality whenever the reliability and time savings seem right!
Please <a href="https://www.testmon.net/">SIGN UP</a> and we'll contact you shortly.
