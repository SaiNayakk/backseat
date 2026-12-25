import subprocess
import sys


def test_cli_starts_without_loading_the_network_libraries():
    code = (
        "import sys, backseat.cli; "
        "print([m for m in ('httpx', 'paramiko', 'backseat.health', 'backseat.ssh') if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_missing_paramiko_is_a_clean_error(monkeypatch, capsys):
    import pytest
    import typer

    from backseat import cli

    monkeypatch.setitem(sys.modules, "paramiko", None)
    monkeypatch.delitem(sys.modules, "backseat.ssh", raising=False)
    monkeypatch.delattr("backseat.ssh", raising=False)
    with pytest.raises(typer.Exit):
        cli._ssh_client(None, None)
    assert "backseat[deploy]" in capsys.readouterr().err
