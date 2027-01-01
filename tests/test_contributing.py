from pathlib import Path


def test_pthread_guidance_is_scoped_to_observed_device():
    guide = (Path(__file__).resolve().parents[1] / "CONTRIBUTING.md").read_text()
    artifacts = guide.split("## NetBSD Artifacts\n", 1)[1].split("\n## ", 1)[0]
    notes = guide.split("## Device-Specific Notes\n", 1)[1].split("\n## ", 1)[0]
    threading_note = next(bullet for bullet in notes.split("\n- ") if "no-pthread" in bullet)

    assert "pthread ABI compatibility" in artifacts
    assert "Time Capsule targets do not support pthread" not in notes
    for term in ("ARM AirPort Extreme", "NetBSD 6", "NetBSD 7", "ucontext_t", "mcontext_t", "LWP park"):
        assert term in threading_note
