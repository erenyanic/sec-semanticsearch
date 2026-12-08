"""The settings catalogue (D108) and settings errors that hide values (D4, S-1.4 c).

Every entry's bounds, choices and type are tested automatically from the
catalogue; every cross-check has a refusal test; a lock checks that every
entry has a field and a reader; a static check finds environment reads
outside the catalogue. Each test clears every catalogue variable first, so
the developer's ``.env`` (loaded into ``os.environ`` at import) never leaks
into a case.
"""

import ast
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import sec_semantic_search.core.logging as log_module
from sec_semantic_search.config import catalogue
from sec_semantic_search.config.catalogue import ChangedBy, Layer, Scope, TakesEffect
from sec_semantic_search.config.settings import (
    ApiSettings,
    ChunkingSettings,
    DatabaseSettings,
    EdgarSettings,
    EmbeddingSettings,
    HuggingFaceSettings,
    LoggingSettings,
    SearchSettings,
    Settings,
    SettingsError,
    load_section,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "sec_semantic_search"

SECTION_CLASSES = {
    cls.section: cls
    for cls in (
        EdgarSettings,
        EmbeddingSettings,
        ChunkingSettings,
        DatabaseSettings,
        SearchSettings,
        LoggingSettings,
        HuggingFaceSettings,
        ApiSettings,
    )
}

# A value no rule text contains, so "the value is not in the message" means
# something.
MARK = "7919"

# Values that keep a section's cross-checks satisfied while one entry is
# pushed to a bound.
COMPANIONS = {
    "CHUNKING_TOKEN_LIMIT": {"CHUNKING_TOLERANCE": "0", "CHUNKING_OVERLAP": "0"},
    "CHUNKING_TOLERANCE": {"CHUNKING_TOKEN_LIMIT": "100000"},
    "CHUNKING_OVERLAP": {"CHUNKING_TOKEN_LIMIT": "100000"},
}


@pytest.fixture
def clean_env(monkeypatch):
    for entry in catalogue.ENTRIES:
        monkeypatch.delenv(entry.key, raising=False)
    return monkeypatch


def _load(entry: catalogue.Entry):
    return load_section(SECTION_CLASSES[entry.section])


def _set(monkeypatch, env: dict[str, str]) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _refusal(monkeypatch, entry: catalogue.Entry, value: str) -> str:
    _set(monkeypatch, {**COMPANIONS.get(entry.key, {}), entry.key: value})
    with pytest.raises(SettingsError) as raised:
        _load(entry)
    return str(raised.value)


def _assert_names_not_echoes(message: str, key: str, value: str) -> None:
    assert key in message
    assert value not in message
    assert "input_value" not in message


def _number(entry: catalogue.Entry, value: float) -> str:
    return str(int(value)) if entry.type is int else repr(float(value))


BOUNDED = [e for e in catalogue.ENTRIES if e.minimum is not None or e.maximum is not None]
CHOICES = [e for e in catalogue.ENTRIES if e.choices]
NUMERIC = [e for e in catalogue.ENTRIES if e.type in (int, float)]
PLAIN_BOOL = [e for e in catalogue.ENTRIES if e.type is bool and not e.choices]


# ---------------------------------------------------------------------------
# The catalogue's shape, locked to the settings classes
# ---------------------------------------------------------------------------


@pytest.mark.decision("D108")
class TestCatalogueShape:
    def test_keys_are_unique(self):
        keys = [e.key for e in catalogue.ENTRIES]
        assert len(keys) == len(set(keys))

    def test_root_sections_are_the_catalogue_sections(self):
        assert set(Settings.model_fields) == set(catalogue.SECTION_PREFIXES)
        for name, cls in SECTION_CLASSES.items():
            assert Settings.model_fields[name].annotation is cls
            assert cls.model_config["env_prefix"] == catalogue.SECTION_PREFIXES[name]

    @pytest.mark.parametrize("section", sorted(catalogue.SECTION_PREFIXES))
    def test_one_entry_per_field_and_one_field_per_entry(self, section):
        fields = set(SECTION_CLASSES[section].model_fields)
        entries = {e.field for e in catalogue.section_entries(section)}
        assert fields == entries

    @pytest.mark.parametrize("entry", catalogue.ENTRIES, ids=lambda e: e.key)
    def test_field_type_default_and_variable_come_from_the_entry(self, entry):
        field = SECTION_CLASSES[entry.section].model_fields[entry.field]
        assert field.annotation == entry.type
        default = field.default_factory() if field.default_factory else field.default
        expected = list(entry.default) if isinstance(entry.default, tuple) else entry.default
        assert default == expected
        assert field.validation_alias == (entry.key if entry.needs_alias else None)

    @pytest.mark.parametrize("entry", catalogue.ENTRIES, ids=lambda e: e.key)
    def test_every_entry_declares_its_attributes(self, entry):
        assert entry.description
        assert isinstance(entry.secret, bool)
        assert isinstance(entry.scope, Scope)
        assert isinstance(entry.layer, Layer)
        assert isinstance(entry.changed_by, ChangedBy)
        assert isinstance(entry.takes_effect, TakesEffect)
        # Step 0 holds terminal settings only (the browser layer is step 3).
        assert (entry.layer, entry.scope, entry.changed_by) == (
            Layer.TERMINAL,
            Scope.INSTALLATION,
            ChangedBy.ADMIN,
        )
        if entry.choices:
            assert entry.type in (str, bool)
        if entry.minimum is not None or entry.maximum is not None:
            assert entry.type in (int, float)

    def test_secret_entries(self):
        secrets = {e.key for e in catalogue.ENTRIES if e.secret}
        assert secrets == {"DB_ENCRYPTION_KEY", "HUGGING_FACE_TOKEN", "API_KEY", "API_ADMIN_KEY"}

    def test_cross_checks_name_catalogue_keys(self):
        names = [check.name for check in catalogue.CROSS_CHECKS]
        assert len(names) == len(set(names))
        for check in catalogue.CROSS_CHECKS:
            assert len(check.keys) >= 2
            assert set(check.keys) <= set(catalogue.BY_KEY)
            for key in check.keys:
                assert check in catalogue.cross_checks_for(key)

    @pytest.mark.parametrize("entry", catalogue.ENTRIES, ids=lambda e: e.key)
    def test_default_is_accepted(self, clean_env, entry):
        expected = list(entry.default) if isinstance(entry.default, tuple) else entry.default
        assert getattr(_load(entry), entry.field) == expected


# ---------------------------------------------------------------------------
# Every entry has a reader (lock)
# ---------------------------------------------------------------------------

# Entries read only inside the settings module, with the reason.
READ_IN_SETTINGS = {
    "DB_ENCRYPTION_KEY_FILE": "DatabaseSettings resolves it into DB_ENCRYPTION_KEY",
}


def _section_producers(tree: ast.Module) -> dict[str, str]:
    """Functions in a module whose return annotation is a section class."""
    by_class = {cls.__name__: section for section, cls in SECTION_CLASSES.items()}
    producers = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and isinstance(node.returns, ast.Name):
            if node.returns.id in by_class:
                producers[node.name] = by_class[node.returns.id]
    return producers


def _section_of(node: ast.expr, names: dict[str, str], producers: dict[str, str]) -> str | None:
    """The section an expression evaluates to, if it can be told statically."""
    by_class = {cls.__name__: section for section, cls in SECTION_CLASSES.items()}
    if isinstance(node, ast.Attribute) and node.attr in catalogue.SECTION_PREFIXES:
        return node.attr
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in by_class:
            return by_class[node.func.id]
        if node.func.id in producers:
            return producers[node.func.id]
        if node.func.id == "load_section" and node.args and isinstance(node.args[0], ast.Name):
            return by_class.get(node.args[0].id)
    return None


def find_readers(root: Path, skip: set[str]) -> set[str]:
    """Catalogue keys read as ``<section>.<field>`` anywhere under ``root``."""
    read: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        if path.relative_to(root).as_posix() in skip:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        producers = _section_producers(tree)
        scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))]
        for scope in scopes:
            names: dict[str, str] = {}
            for node in ast.walk(scope):
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target = node.targets[0]
                    section = _section_of(node.value, names, producers)
                    if isinstance(target, ast.Name) and section:
                        names[target.id] = section
            for node in ast.walk(scope):
                if isinstance(node, ast.Attribute):
                    section = _section_of(node.value, names, producers)
                    entry = catalogue.BY_FIELD.get((section or "", node.attr))
                    if entry is not None:
                        read.add(entry.key)
    return read


@pytest.mark.decision("D108")
class TestEveryEntryHasAReader:
    def test_every_entry_is_read_outside_the_settings_module(self):
        read = find_readers(SRC, skip={"config/catalogue.py", "config/settings.py"})
        unread = {e.key for e in catalogue.ENTRIES} - read - set(READ_IN_SETTINGS)
        assert unread == set()

    def test_entries_read_in_the_settings_module_are_read_there(self):
        source = (SRC / "config" / "settings.py").read_text(encoding="utf-8")
        for key in READ_IN_SETTINGS:
            assert f"self.{catalogue.entry(key).field}" in source

    def test_the_lock_finds_a_missing_reader(self, tmp_path):
        (tmp_path / "mod.py").write_text(
            textwrap.dedent(
                """
                from x import get_settings, load_section, LoggingSettings

                def f() -> None:
                    api = get_settings().api
                    print(api.port, get_settings().search.top_k)
                    log = load_section(LoggingSettings)
                    print(log.level)
                """
            )
        )
        read = find_readers(tmp_path, skip=set())
        assert read == {"API_PORT", "SEARCH_TOP_K", "LOG_LEVEL"}
        assert "API_HOST" not in read


# ---------------------------------------------------------------------------
# Bounds, choices and types, tested automatically from the catalogue
# ---------------------------------------------------------------------------


@pytest.mark.decision("D108")
class TestBounds:
    @pytest.mark.parametrize("entry", BOUNDED, ids=lambda e: e.key)
    def test_bounds_are_accepted(self, clean_env, entry):
        for bound in (entry.minimum, entry.maximum):
            if bound is None:
                continue
            _set(clean_env, {**COMPANIONS.get(entry.key, {}), entry.key: _number(entry, bound)})
            assert getattr(_load(entry), entry.field) == bound

    @pytest.mark.parametrize("entry", BOUNDED, ids=lambda e: e.key)
    def test_just_outside_a_bound_is_refused(self, clean_env, entry):
        if entry.minimum is not None:
            message = _refusal(clean_env, entry, _number(entry, entry.minimum - 1))
            assert entry.key in message
        if entry.maximum is not None:
            message = _refusal(clean_env, entry, _number(entry, entry.maximum + 1))
            assert entry.key in message

    @pytest.mark.parametrize("entry", BOUNDED, ids=lambda e: e.key)
    def test_refusal_names_the_variable_not_the_value(self, clean_env, entry):
        if entry.minimum is not None:
            value = _number(entry, entry.minimum - int(MARK))
        else:
            value = _number(entry, entry.maximum + int(MARK))
        _assert_names_not_echoes(_refusal(clean_env, entry, value), entry.key, value)

    @pytest.mark.parametrize("entry", CHOICES, ids=lambda e: e.key)
    def test_every_choice_is_accepted_in_any_case(self, clean_env, entry):
        for choice in entry.choices:
            for spelling in (choice, choice.swapcase()):
                clean_env.setenv(entry.key, spelling)
                _load(entry)

    @pytest.mark.parametrize("entry", CHOICES, ids=lambda e: e.key)
    def test_an_unknown_choice_is_refused(self, clean_env, entry):
        value = f"unknown{MARK}"
        message = _refusal(clean_env, entry, value)
        _assert_names_not_echoes(message, entry.key, value)
        assert entry.choice_rule() in message

    @pytest.mark.parametrize("entry", NUMERIC, ids=lambda e: e.key)
    def test_a_non_number_is_refused(self, clean_env, entry):
        value = f"ten{MARK}MB"
        _assert_names_not_echoes(_refusal(clean_env, entry, value), entry.key, value)

    @pytest.mark.parametrize("entry", PLAIN_BOOL, ids=lambda e: e.key)
    def test_a_non_boolean_is_refused(self, clean_env, entry):
        value = f"maybe{MARK}"
        _assert_names_not_echoes(_refusal(clean_env, entry, value), entry.key, value)

    def test_a_list_that_is_not_json_is_refused(self, clean_env):
        entry = catalogue.entry("API_CORS_ORIGINS")
        value = f"https://evil{MARK}.example"
        _assert_names_not_echoes(_refusal(clean_env, entry, value), entry.key, value)

    def test_log_level_is_stored_in_upper_case(self, clean_env):
        clean_env.setenv("LOG_LEVEL", "warning")
        assert load_section(LoggingSettings).level == "WARNING"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("1", True), ("TRUE", True), ("yes", True), ("", False), ("0", False), ("No", False)],
    )
    def test_redact_queries_flag_values(self, clean_env, value, expected):
        clean_env.setenv("LOG_REDACT_QUERIES", value)
        assert load_section(LoggingSettings).redact_queries is expected


# ---------------------------------------------------------------------------
# Every cross-check has a refusal test
# ---------------------------------------------------------------------------

KEY_FILE_CONTENT = f"file-held-key-{MARK}"
DIRECT_KEY = f"Zq9xK-direct-key-{MARK}"

VIOLATIONS: dict[str, dict[str, str]] = {
    "chunking-tolerance-below-limit": {"CHUNKING_TOKEN_LIMIT": "40", "CHUNKING_TOLERANCE": "40"},
    "chunking-overlap-at-most-half": {"CHUNKING_TOKEN_LIMIT": "40", "CHUNKING_OVERLAP": "21"},
    "encryption-key-one-source": {"DB_ENCRYPTION_KEY": DIRECT_KEY, "DB_ENCRYPTION_KEY_FILE": ""},
}


@pytest.mark.decision("D108")
class TestCrossChecks:
    def test_every_cross_check_has_a_refusal_case(self):
        assert set(VIOLATIONS) == {check.name for check in catalogue.CROSS_CHECKS}

    @pytest.mark.parametrize("check", catalogue.CROSS_CHECKS, ids=lambda c: c.name)
    def test_refuses_with_the_rule_text_and_no_value(self, clean_env, tmp_path, check):
        env = dict(VIOLATIONS[check.name])
        if "DB_ENCRYPTION_KEY_FILE" in env:
            key_file = tmp_path / f"key{MARK}.txt"
            key_file.write_text(KEY_FILE_CONTENT)
            env["DB_ENCRYPTION_KEY_FILE"] = str(key_file)
        _set(clean_env, env)
        section = catalogue.entry(check.keys[0]).section
        with pytest.raises(SettingsError) as raised:
            load_section(SECTION_CLASSES[section])
        message = str(raised.value)
        assert check.rule in message
        for value in env.values():
            assert value not in message
        assert KEY_FILE_CONTENT not in message

    @pytest.mark.parametrize("check", catalogue.CROSS_CHECKS, ids=lambda c: c.name)
    def test_the_rule_holds_on_the_defaults(self, check):
        values = {key: catalogue.entry(key).default for key in check.keys}
        assert check.holds(values)


# ---------------------------------------------------------------------------
# Settings errors name the variable, never the value (D4, S-1.4 c)
# ---------------------------------------------------------------------------

# A failure to trigger in each section that holds a secret beside other fields.
SECTION_FAILURES = {
    "database": {"DB_MAX_FILINGS": "-1"},
    "api": {"API_PORT": "0"},
}

BOOT = """
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False  # never the developer's .env
from sec_semantic_search.config import get_settings
get_settings()
"""


@pytest.mark.security
@pytest.mark.decision("D4")
class TestSettingsErrorsHideValues:
    def test_boot_error_with_both_key_sources_hides_the_key(self, tmp_path):
        key_file = tmp_path / "db.key"
        key_file.write_text(KEY_FILE_CONTENT)
        env = {
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(SRC.parent),
            "DB_ENCRYPTION_KEY": DIRECT_KEY,
            "DB_ENCRYPTION_KEY_FILE": str(key_file),
        }
        result = subprocess.run(
            [sys.executable, "-c", BOOT],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "DB_ENCRYPTION_KEY" in output
        assert "mutually exclusive" in output
        # pydantic shortens a long input in the middle, so look for the start.
        assert DIRECT_KEY[:5] not in output
        assert KEY_FILE_CONTENT not in output
        assert "input_value" not in output

    @pytest.mark.parametrize(
        "secret", [e for e in catalogue.ENTRIES if e.secret], ids=lambda e: e.key
    )
    def test_a_failure_beside_a_secret_does_not_print_it(self, clean_env, secret):
        failure = SECTION_FAILURES.get(secret.section)
        if failure is None:
            # A section with only the secret in it has nothing else to fail.
            assert [e.key for e in catalogue.section_entries(secret.section)] == [secret.key]
            return
        value = f"Zq9xK-{secret.key.lower()}-{MARK}"
        _set(clean_env, {secret.key: value, **failure})
        with pytest.raises(SettingsError) as raised:
            _load(secret)
        assert value[:5] not in str(raised.value)
        assert "input_value" not in str(raised.value)

    def test_key_file_errors_do_not_print_the_path(self, clean_env, tmp_path):
        missing = tmp_path / f"missing{MARK}" / "db.key"
        clean_env.setenv("DB_ENCRYPTION_KEY_FILE", str(missing))
        with pytest.raises(SettingsError, match="DB_ENCRYPTION_KEY_FILE does not exist") as raised:
            load_section(DatabaseSettings)
        assert MARK not in str(raised.value)

    def test_a_key_file_that_is_not_text_is_refused_without_its_bytes(self, clean_env, tmp_path):
        key_file = tmp_path / f"binary{MARK}.key"
        key_file.write_bytes(b"\xff\xfe\xfa-secret")
        clean_env.setenv("DB_ENCRYPTION_KEY_FILE", str(key_file))
        with pytest.raises(SettingsError, match="cannot be read as text") as raised:
            load_section(DatabaseSettings)
        message = str(raised.value)
        assert MARK not in message
        assert "0xff" not in message

    def test_a_bad_database_path_names_the_variable_not_the_path(self, clean_env, tmp_path):
        outside = str(tmp_path / f"outside{MARK}")
        clean_env.setenv("DB_METADATA_DB_PATH", outside)
        with pytest.raises(SettingsError) as raised:
            load_section(DatabaseSettings)
        _assert_names_not_echoes(str(raised.value), "DB_METADATA_DB_PATH", outside)

    def test_a_bad_log_file_size_gives_a_validated_message(self, clean_env, tmp_path):
        clean_env.setenv("LOG_FILE_PATH", str(tmp_path / "app.log"))
        clean_env.setenv("LOG_FILE_MAX_BYTES", "10MB")
        log_module._logging_configured = False
        try:
            with pytest.raises(SettingsError) as raised:
                log_module.configure_logging()
        finally:
            log_module._logging_configured = False
        message = str(raised.value)
        assert "LOG_FILE_MAX_BYTES" in message
        assert "10MB" not in message
        assert "invalid literal" not in message

    def test_a_mistyped_redaction_flag_refuses_instead_of_logging_the_query(self, clean_env):
        clean_env.setenv("LOG_REDACT_QUERIES", "ture")
        with pytest.raises(SettingsError, match="LOG_REDACT_QUERIES"):
            log_module.redact_for_log("revenue guidance")


# ---------------------------------------------------------------------------
# No module reads a setting from the environment outside the catalogue
# ---------------------------------------------------------------------------

# (file, reason) for each allowed use of os.environ outside the settings.
ALLOWED_ENV_WRITES = {
    "pipeline/embed.py": "writes HF_TOKEN for huggingface_hub; reads nothing",
}


def find_environment_reads(root: Path) -> list[str]:
    """``os.environ`` and ``getenv`` uses under ``root``; an allowed write passes."""
    found = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name in ("environ", "environb", "getenv", "getenvb"):
                        found.append(f"{rel}:{node.lineno}")
            if not (
                isinstance(node, ast.Attribute)
                and node.attr in ("environ", "environb", "getenv", "getenvb")
            ):
                continue
            parent = parents.get(node)
            is_store = isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Store)
            if is_store and rel in ALLOWED_ENV_WRITES:
                continue
            found.append(f"{rel}:{node.lineno}")
    return found


@pytest.mark.decision("D108")
class TestNoEnvironmentReadsOutsideTheCatalogue:
    def test_src_reads_no_environment_variable_directly(self):
        assert find_environment_reads(SRC) == []

    def test_the_check_finds_each_form_of_read(self, tmp_path):
        (tmp_path / "pipeline").mkdir()
        (tmp_path / "a.py").write_text('import os\nx = os.environ.get("LOG_LEVEL")\n')
        (tmp_path / "b.py").write_text('import os\nx = os.getenv("LOG_LEVEL")\n')
        (tmp_path / "c.py").write_text("from os import environ\n")
        (tmp_path / "d.py").write_text('import os\nx = os.environ["LOG_LEVEL"]\n')
        (tmp_path / "pipeline" / "embed.py").write_text(
            'import os\nos.environ["HF_TOKEN"] = "t"\nx = os.environ["HF_TOKEN"]\n'
        )
        found = find_environment_reads(tmp_path)
        assert found == ["a.py:2", "b.py:2", "c.py:1", "d.py:2", "pipeline/embed.py:3"]
