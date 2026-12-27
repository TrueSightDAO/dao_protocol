"""KAN-336: attachments may only reach an allowlisted GitHub destination.

Before this gate, `github_upload` posted the bytes to whatever
`github.com/<owner>/<repo>/(blob|tree)/<branch>/<path>` URL appeared in the signed text, so
any ACTIVE key could plant a file at any path in any repo the Edgar PAT can write.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from truesight_dao_client.server.services import github_upload, upload_allowlist
from truesight_dao_client.server.services.upload_allowlist import check_destination, signer_folder

EMAIL = "ada@example.com"
FOLDER = signer_folder(EMAIL)
OTHER_FOLDER = signer_folder("eve@example.com")


def _settings(pat="testpat"):
    return SimpleNamespace(github_pat=pat)


@pytest.fixture
def gh(monkeypatch):
    """Stub the GitHub contents API; records every PUT url."""
    state = {"puts": [], "get": 404}

    monkeypatch.setattr(github_upload, "get_settings", lambda: _settings())
    monkeypatch.setattr(
        github_upload.requests,
        "get",
        lambda *a, **k: SimpleNamespace(status_code=state["get"]),
    )
    monkeypatch.setattr(
        github_upload.requests,
        "put",
        lambda url, **k: state["puts"].append(url) or SimpleNamespace(status_code=201),
    )
    return state


# --------------------------------------------------------------- the signer folder


def test_signer_folder_is_sha256_of_the_lowercased_trimmed_email():
    assert FOLDER == signer_folder("  Ada@Example.COM  ")
    assert FOLDER != OTHER_FOLDER


# --------------------------------------------------------------- allowed destinations


@pytest.mark.parametrize(
    "repo, path",
    [
        (".github", "assets/receipt-2026-12-26.pdf"),
        (".github", "assets/photo.JPG"),
        (".github", "assets/name%20with%20spaces.jpg"),
        ("agentic_ai_context_check_UNUSED_PLACEHOLDER", "nope"),
        ("fda_fsvp", "suppliers/coopercabruca/fsvp_plan.pdf"),
        ("fda_fsvp", "public_declarations/declaration-2026.md"),
        ("store_interaction_attachments", "invoices/INV-1001.png"),
        ("lineage-assets", "pngs/2024OSCAR_20260121_12.png"),
        ("sunmint", "images/tree-001.jpg"),
        ("agroverse-designs", f"designs/{FOLDER}/art.png"),
        ("agroverse-designs", f"designs/{FOLDER}/art.bg.png"),
        ("agroverse-designs", f"designs/{FOLDER}/1712345678123.layers.json"),
        ("notarizations", "20261227120000_gary_teh_scan.pdf"),
        ("notarizations", "20261227120000_gary_teh_photo.png"),
    ],
)
def test_allowlisted_destinations(repo, path):
    if repo.startswith("agentic_ai_context_check"):
        # the context repo is deliberately NOT an attachment destination (Sophia reads it)
        assert (
            check_destination("TrueSightDAO", "agentic_ai_context", "main", "dao/x.pdf", EMAIL)[0]
            is False
        )
        return
    assert check_destination("TrueSightDAO", repo, "main", path, EMAIL) == (True, "ok")


def test_repo_and_owner_match_is_case_insensitive():
    assert check_destination("truesightdao", ".GITHUB", "main", "assets/a.pdf", EMAIL)[0] is True


# --------------------------------------------------------------- refused destinations


@pytest.mark.parametrize(
    "owner, repo, branch, path, expected_reason",
    [
        # a different owner entirely
        ("KrakeIO", ".github", "main", "assets/x.pdf", "owner"),
        # repos the PAT can write but that no attachment flow should touch
        ("TrueSightDAO", "tokenomics", "main", "google_app_scripts/x.pdf", "not an allowlisted"),
        ("TrueSightDAO", "truesight_me_prod", "main", "index.pdf", "not an allowlisted"),
        ("TrueSightDAO", "qr_codes", "main", "x.pdf", "not an allowlisted"),
        # allowed repo, path outside the allowlisted prefix
        ("TrueSightDAO", ".github", "main", ".github/workflows/x.pdf", "outside"),
        ("TrueSightDAO", ".github", "main", "README.pdf", "outside"),
        ("TrueSightDAO", "agroverse-designs", "main", "other/x.png", "outside"),
        # traversal / unsafe paths
        ("TrueSightDAO", ".github", "main", "assets/../workflows/x.pdf", "unsafe path"),
        ("TrueSightDAO", ".github", "main", "assets/a/../../x.pdf", "unsafe path"),
        ("TrueSightDAO", ".github", "main", "/assets/x.pdf", "unsafe path"),
        ("TrueSightDAO", ".github", "main", "assets\\x.pdf", "unsafe path"),
        ("TrueSightDAO", ".github", "main", "assets//x.pdf", "unsafe path"),
        ("TrueSightDAO", ".github", "main", "assets/x.pdf/", "unsafe path"),
        # extensions that a browser, a workflow runner or a cron could execute/interpret
        ("TrueSightDAO", ".github", "main", "assets/x.html", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.js", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.svg", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.yml", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.py", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.gs", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.json", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/noextension", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/.gitignore", "extension"),
        # per-repo extension narrowing
        ("TrueSightDAO", "lineage-assets", "main", "pngs/x.pdf", "extension"),
        ("TrueSightDAO", "sunmint", "main", "images/x.pdf", "extension"),
        # .json stays refused everywhere EXCEPT the studio's "<id>.layers.json" suffix
        ("TrueSightDAO", ".github", "main", "assets/x.json", "extension"),
        ("TrueSightDAO", ".github", "main", "assets/x.layers.json", "extension"),
        ("TrueSightDAO", "fda_fsvp", "main", "suppliers/x.layers.json", "extension"),
        ("TrueSightDAO", "notarizations", "main", "x.layers.json", "extension"),
        ("TrueSightDAO", "agroverse-designs", "main", "designs/x.png", "signer's own folder"),
        (
            "TrueSightDAO",
            "agroverse-designs",
            "main",
            f"designs/{FOLDER}/x.bg.json",
            "extension",
        ),
        # the suffix is not a wildcard: the design id must precede it
        (
            "TrueSightDAO",
            "agroverse-designs",
            "main",
            f"designs/{FOLDER}/.layers.json",
            "extension",
        ),
        # notarizations takes ROOT-level files only
        ("TrueSightDAO", "notarizations", "main", "sub/dir/x.pdf", "repo root"),
        # branch is pinned
        ("TrueSightDAO", ".github", "feature/x", "assets/x.pdf", "branch"),
        ("TrueSightDAO", ".github", "refs/heads/main", "assets/x.pdf", "branch"),
    ],
)
def test_refused_destinations(owner, repo, branch, path, expected_reason):
    ok, reason = check_destination(owner, repo, branch, path, EMAIL)
    assert ok is False
    assert expected_reason in reason


def test_no_verified_signer_is_refused_even_for_an_allowed_destination():
    for signer in (None, "", "   "):
        ok, reason = check_destination("TrueSightDAO", ".github", "main", "assets/a.pdf", signer)
        assert ok is False
        assert reason == "no verified ACTIVE signer"


# --------------------------------------------------- per-person design folders (KAN-327)


def test_designs_only_into_the_signers_own_folder():
    assert check_destination(
        "TrueSightDAO", "agroverse-designs", "main", f"designs/{FOLDER}/art.png", EMAIL
    ) == (True, "ok")
    ok, reason = check_destination(
        "TrueSightDAO", "agroverse-designs", "main", f"designs/{OTHER_FOLDER}/art.png", EMAIL
    )
    assert ok is False and "signer's own folder" in reason


@pytest.mark.parametrize(
    "path", ["designs/art.png", f"designs/{FOLDER}", f"designs/{FOLDER}/art.pdf"]
)
def test_designs_without_a_signer_folder_or_with_a_bad_extension(path):
    assert check_destination("TrueSightDAO", "agroverse-designs", "main", path, EMAIL)[0] is False


# --------------------------------------------------------------- github_upload wiring


def test_upload_writes_when_the_destination_is_allowlisted(gh):
    text = "Receipt at https://github.com/TrueSightDAO/.github/blob/main/assets/r.pdf"
    assert github_upload.upload_if_referenced(text, b"PDFBYTES", signer_email=EMAIL) is True
    assert gh["puts"] == ["https://api.github.com/repos/TrueSightDAO/.github/contents/assets/r.pdf"]


def test_upload_is_refused_before_any_write_for_a_planted_destination(gh):
    text = "https://github.com/TrueSightDAO/tokenomics/blob/main/google_app_scripts/x.pdf"
    assert github_upload.upload_if_referenced(text, b"PDFBYTES", signer_email=EMAIL) is False
    assert gh["puts"] == []


def test_upload_without_a_signer_is_refused(gh):
    text = "https://github.com/TrueSightDAO/.github/blob/main/assets/r.pdf"
    assert github_upload.upload_if_referenced(text, b"PDFBYTES") is False
    assert gh["puts"] == []


def test_upload_all_validates_every_destination_before_writing(gh):
    text = (
        "a https://github.com/TrueSightDAO/.github/blob/main/assets/one.jpg\n"
        "b https://github.com/TrueSightDAO/.github/blob/main/assets/two.html"
    )
    files = [("one.jpg", b"1"), ("two.html", b"2")]
    assert github_upload.upload_all_if_referenced(text, files, signer_email=EMAIL) is False
    assert gh["puts"] == []  # all-or-nothing: the allowed first file is NOT written


def test_upload_all_writes_every_allowlisted_destination(gh):
    text = (
        "a https://github.com/TrueSightDAO/.github/blob/main/assets/one.jpg\n"
        "b https://github.com/TrueSightDAO/sunmint/tree/main/images/two.png"
    )
    files = [("one.jpg", b"1"), ("two.png", b"2")]
    assert github_upload.upload_all_if_referenced(text, files, signer_email=EMAIL) is True
    assert [u.rsplit("/contents/", 1)[1] for u in gh["puts"]] == [
        "assets/one.jpg",
        "images/two.png",
    ]


def test_the_inventory_table_names_only_truesightdao_repos():
    assert upload_allowlist.ALLOWED_OWNER == "truesightdao"
    for rule in upload_allowlist.RULES:
        assert rule.branches == ("main",)
        if rule.root_only:
            assert rule.prefixes == ("",)
        else:
            assert rule.prefixes and all(p.endswith("/") for p in rule.prefixes)
        assert not any(e in rule.extensions for e in (".html", ".js", ".yml", ".py", ".json"))


def test_only_the_design_studio_may_write_json_and_only_as_a_layers_suffix():
    with_suffixes = {r.repo: r.suffixes for r in upload_allowlist.RULES if r.suffixes}
    assert with_suffixes == {"agroverse-designs": (".layers.json",)}


def test_only_notarizations_is_root_level():
    assert [r.repo for r in upload_allowlist.RULES if r.root_only] == ["notarizations"]


# ------------------------------------ the two real callers, with the URLs they build


def _url_re_parts(url):
    """The (owner, repo, branch, path) github_upload parses out of a GitHub URL."""
    m = github_upload._URL_RE.search(url)
    assert m is not None, url
    return m.group(1), m.group(2), m.group(3), m.group(4).strip()


def test_white_label_studio_save_trio_is_accepted(gh):
    """agroverse-designs js/white-label.js (~line 1167) builds these three URLs.

    `<folder>.png`, `<folder>.layers.json`, `<folder>.bg.png` where folder is
    `.../blob/main/designs/<emailHash>/<designId>` and designId is crypto.randomUUID().
    """
    gh_repo = "TrueSightDAO/agroverse-designs"
    design_id = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    folder = "https://github.com/" + gh_repo + "/blob/main/designs/" + FOLDER + "/" + design_id
    layers_url = folder + ".layers.json"
    bg_url = folder + ".bg.png"
    png_url = folder + ".png"
    text = (
        "[DESIGN UPLOAD EVENT]\n"
        f"Destination Design File Location: {png_url}\n"
        f"Layers File Location: {layers_url}\n"
        f"Background File Location: {bg_url}\n"
    )
    files = [
        ("custom-bar.png", b"PNG"),
        (design_id + ".layers.json", b"{}"),
        (design_id + ".bg.png", b"BG"),
    ]
    assert github_upload.upload_all_if_referenced(text, files, signer_email=EMAIL) is True
    assert [u.rsplit("/contents/", 1)[1] for u in gh["puts"]] == [
        f"designs/{FOLDER}/{design_id}.png",
        f"designs/{FOLDER}/{design_id}.layers.json",
        f"designs/{FOLDER}/{design_id}.bg.png",
    ]


def test_white_label_studio_layers_json_into_another_customers_folder_is_refused(gh):
    """The layers file is bound to the signer exactly like the PNG is (KAN-327)."""
    design_id = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    url = (
        f"https://github.com/TrueSightDAO/agroverse-designs/blob/main/designs/{OTHER_FOLDER}/"
        f"{design_id}.layers.json"
    )
    ok, reason = check_destination(*_url_re_parts(url), EMAIL)
    assert ok is False and "signer's own folder" in reason


def test_notarize_page_upload_url_is_accepted(gh):
    """dapp/notarize.html builds REPO_BASE_URL/notarizations/tree/main/<file> (root level).

    The filename is generateNotarizedFileName(): <ISO timestamp, digits only>_<contributor,
    non-alphanumerics to _>_<original filename, same>.
    """
    ts = "20261227T024648931Z".replace("-", "").replace(":", "").replace(".", "")
    contributor = "gary_teh"
    original = "my_scan.pdf"
    filename = f"{ts}_{contributor}_{original}"
    url = f"https://github.com/TrueSightDAO/notarizations/tree/main/{filename}"
    text = f"[NOTARIZATION EVENT]\nDestination Notarized File Location: {url}\n"
    assert github_upload.upload_if_referenced(text, b"%PDF", signer_email=EMAIL) is True
    assert gh["puts"] == [
        f"https://api.github.com/repos/TrueSightDAO/notarizations/contents/{filename}"
    ]


def test_notarize_page_upload_into_a_subfolder_is_refused(gh):
    """notarize.html never builds a subfolder path -- so a subfolder is refused."""
    url = (
        "https://github.com/TrueSightDAO/notarizations/tree/main/sub/dir/20261227120000_x_scan.pdf"
    )
    text = f"[NOTARIZATION EVENT]\nDestination Notarized File Location: {url}\n"
    assert github_upload.upload_if_referenced(text, b"%PDF", signer_email=EMAIL) is False
    assert gh["puts"] == []


def test_notarize_page_cannot_plant_a_json_file(gh):
    url = "https://github.com/TrueSightDAO/notarizations/tree/main/20261227120000_x_rules.json"
    text = f"[NOTARIZATION EVENT]\nDestination Notarized File Location: {url}\n"
    assert github_upload.upload_if_referenced(text, b"{}", signer_email=EMAIL) is False
    assert gh["puts"] == []
