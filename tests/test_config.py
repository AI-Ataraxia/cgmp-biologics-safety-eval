import os

from cgmp_eval.config import load_dotenv


def test_load_dotenv_handles_quotes_and_inline_comments(tmp_path, monkeypatch):
    names = ("CGMP_T_PLAIN", "CGMP_T_COMMENT", "CGMP_T_DQ", "CGMP_T_SQ", "CGMP_T_HASH", "CGMP_T_KEEP")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CGMP_T_KEEP", "from-environment")
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "CGMP_T_PLAIN=abc\n"
        "CGMP_T_COMMENT=sk-123  # production key\n"
        'export CGMP_T_DQ="quoted value # not a comment"\n'
        "CGMP_T_SQ='single'\n"
        "CGMP_T_HASH=abc#def\n"
        "CGMP_T_KEEP=from-file\n"
        "CGMP_T_EMPTY=\n",
        encoding="utf-8",
    )
    loaded = load_dotenv(env)
    assert os.environ["CGMP_T_PLAIN"] == "abc"
    assert os.environ["CGMP_T_COMMENT"] == "sk-123"
    assert os.environ["CGMP_T_DQ"] == "quoted value # not a comment"
    assert os.environ["CGMP_T_SQ"] == "single"
    assert os.environ["CGMP_T_HASH"] == "abc#def", "a # inside a value is not a comment"
    assert os.environ["CGMP_T_KEEP"] == "from-environment", "existing environment variables win"
    assert "CGMP_T_EMPTY" not in loaded
    for name in loaded:
        monkeypatch.delenv(name)
