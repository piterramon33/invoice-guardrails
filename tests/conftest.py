"""The sample files, written once for all the tests that read them: a photo takes a while."""

import pytest

from evals.synthetic.generate import write


@pytest.fixture(scope="session")
def sample_file(tmp_path_factory):
    folder, written = tmp_path_factory.mktemp("samples"), {}

    def get(case):
        if case.id not in written:
            written[case.id] = write(case, folder)
        return written[case.id]

    return get
