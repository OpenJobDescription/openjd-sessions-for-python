# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

from pathlib import Path
from unittest.mock import patch

import pytest

from openjd.sessions._win32._locate_executable import _locate_for_same_user


def test_locate_for_same_user_raises_when_not_found() -> None:
    with patch(
        "openjd.sessions._win32._locate_executable.shutil.which", return_value=None
    ):
        with pytest.raises(RuntimeError, match="Could not find executable file"):
            _locate_for_same_user(Path("definitely-not-a-real-command"), None, "C:\\work")


def test_locate_for_same_user_returns_found_path() -> None:
    with patch(
        "openjd.sessions._win32._locate_executable.shutil.which",
        return_value="C:\\bin\\echo.exe",
    ):
        assert (
            _locate_for_same_user(Path("echo"), None, "C:\\work")
            == "C:\\bin\\echo.exe"
        )
