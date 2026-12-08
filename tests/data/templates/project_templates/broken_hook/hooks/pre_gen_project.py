"""A cookiecutter hook that always fails, standing in for a broken one.

The ``__main__`` guard is there because pytest's ``python_files`` setting
matches every Python file under ``tests``, so pytest imports this module
while collecting. Cookiecutter runs it as a script, which is when it fails.
"""

import sys

if __name__ == "__main__":
    sys.exit("pre_gen_project: this hook always fails")
