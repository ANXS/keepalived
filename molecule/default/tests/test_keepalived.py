"""Testinfra tests for anxs-keepalived role."""
import os
import time

import testinfra


# --- Phase 5: Basic convergence tests ---


def test_keepalived_installed(host):
    """keepalived package is installed."""
    pkg = host.package("keepalived")
    assert pkg.is_installed


def test_keepalived_running(host):
    """keepalived service is running and enabled."""
    svc = host.service("keepalived")
    assert svc.is_running
    assert svc.is_enabled


def test_keepalived_config_exists(host):
    """keepalived.conf is rendered."""
    cfg = host.file("/etc/keepalived/keepalived.conf")
    assert cfg.exists
    assert cfg.user == "root"
    assert cfg.mode == 0o644


def test_keepalived_config_contains_instance(host):
    """keepalived.conf contains the test VRRP instance."""
    cfg = host.file("/etc/keepalived/keepalived.conf")
    content = cfg.content_string
    assert "vrrp_instance test" in content
    assert "172.28.0.10" in content
    assert "unicast_peer" in content
    assert "nopreempt" in content
    assert "preempt_delay" not in content


def test_keepalived_config_global_defs(host):
    """keepalived.conf has global_defs block."""
    cfg = host.file("/etc/keepalived/keepalived.conf")
    content = cfg.content_string
    assert "global_defs" in content
    assert "enable_script_security" in content


def test_garp_master_refresh_absent_when_unset(host):
    """Neither garp directive is emitted when the instance does not set them.

    Keeps the rendered config byte-identical for consumers that never
    configure them.
    """
    content = host.file("/etc/keepalived/keepalived.conf").content_string
    assert "garp_master_refresh" not in content, (
        "garp_master_refresh was rendered without being configured -- "
        "existing consumers would get a changed config:\n" + content
    )
    assert "garp_master_refresh_repeat" not in content, \
        "garp_master_refresh_repeat was rendered without being configured"


def test_vmac_directives_absent_when_disabled(host):
    """use_vmac false emits neither use_vmac nor vmac_xmit_base.

    vmac_xmit_base defaults to true, so only its nesting inside the use_vmac
    branch keeps it out.
    """
    content = host.file("/etc/keepalived/keepalived.conf").content_string
    assert "use_vmac" not in content, \
        "use_vmac rendered even though the instance sets it false"
    assert "vmac_xmit_base" not in content, \
        "vmac_xmit_base rendered outside the use_vmac branch"


def test_rendered_config_passes_keepalived_config_test(host):
    """keepalived's own parser accepts the config the role shipped."""
    result = host.run("keepalived -t -f /etc/keepalived/keepalived.conf")
    assert result.rc == 0, (
        "keepalived --config-test rejected the shipped config:\n"
        + result.stdout + result.stderr
    )


def test_notify_script_deployed(host):
    """notify script is deployed with correct permissions."""
    script = host.file("/etc/keepalived/notify_test.sh")
    assert script.exists
    assert script.user == "root"
    assert oct(script.mode) == "0o770"
    content = script.content_string
    assert "keepalived_test" in content


def test_check_wrapper_deployed(host):
    """check wrapper is deployed (maint_file is set)."""
    script = host.file("/etc/keepalived/check_wrapper_test.sh")
    assert script.exists
    assert oct(script.mode) == "0o770"
    content = script.content_string
    assert "/var/cache/keepalived-maint" in content


def test_state_directory_exists(host):
    """state directory is created."""
    d = host.file("/var/run/keepalived")
    assert d.exists
    assert d.is_directory


def test_sysctl_nonlocal_bind(host):
    """ip_nonlocal_bind sysctl is set."""
    result = host.sysctl("net.ipv4.ip_nonlocal_bind")
    assert result == 1


# --- Phase 6: VIP convergence and state ---


def _has_vip(host):
    return bool(host.check_output("ip -o -4 addr show to 172.28.0.10/32"))


def _wait_until(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.25)
    return condition()


def _reports_state(host, expected):
    state = host.file("/var/run/keepalived/test")
    return state.exists and state.content_string.strip() == expected


def _cluster_diagnostics(*hosts):
    return "\n".join(host.check_output(
        "hostname; ip -o -4 addr show to 172.28.0.10/32; "
        "cat /var/run/keepalived/test; "
        "journalctl -u keepalived.service --no-pager -n 24"
    ) for host in hosts)


def test_vip_initial_convergence(host):
    """The elected master owns the VIP and the backup does not."""
    # give keepalived time to settle
    time.sleep(5)
    state = host.file("/var/run/keepalived/test").content_string.strip()
    if _has_vip(host):
        assert state == "leader", "VIP owner should report leader state"
    else:
        assert state == "failover", "node without VIP should report failover state"


def test_state_file_written(host):
    """notify script writes state file on transition."""
    time.sleep(5)
    state_file = host.file("/var/run/keepalived/test")
    assert state_file.exists, "state file should exist after convergence"
    content = state_file.content_string.strip()
    if _has_vip(host):
        assert content == "leader", "VIP owner state file should say 'leader'"
    else:
        assert content == "failover", \
            "node without VIP state file should say 'failover'"


def test_maintenance_mode_failover(pytestconfig):
    """Both peers retain the VIP after the drained peer recovers."""
    inventory = (pytestconfig.getoption("--ansible-inventory")
                 or os.environ.get("MOLECULE_INVENTORY_FILE"))
    assert inventory, "the failover test requires the Molecule inventory"
    first, second = testinfra.get_hosts(
        ["ansible://keepalived_nodes"], ansible_inventory=inventory
    )
    assert _wait_until(lambda: _has_vip(first) != _has_vip(second)), (
        "exactly one peer must own the VIP before the test\n"
        + _cluster_diagnostics(first, second)
    )
    owner, backup = (first, second) if _has_vip(first) else (second, first)

    for drained, peer in ((owner, backup), (backup, owner)):
        def peer_owns_vip():
            return _has_vip(peer) and not _has_vip(drained)

        try:
            drained.check_output("touch /var/cache/keepalived-maint")
            assert _wait_until(
                lambda: peer_owns_vip() and _reports_state(drained, "error")
            ), (
                "the peer must take the VIP while the former owner is in FAULT\n"
                + _cluster_diagnostics(drained, peer)
            )
        finally:
            drained.check_output("rm -f /var/cache/keepalived-maint")

        assert _wait_until(
            lambda: peer_owns_vip() and _reports_state(drained, "failover")
        ), (
            "the former owner must recover to BACKUP while the peer owns the VIP\n"
            + _cluster_diagnostics(drained, peer)
        )

        # Observe a full master-down interval at the fixture's one-second advert rate.
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            assert peer_owns_vip(), (
                "the recovered peer took the VIP after reaching BACKUP\n"
                + _cluster_diagnostics(drained, peer)
            )
            time.sleep(0.25)


def test_check_wrapper_maint_logic(host):
    """Check wrapper script correctly detects maint file."""
    # without maint file, wrapper should exit 0
    result = host.run("/etc/keepalived/check_wrapper_test.sh")
    assert result.rc == 0, "wrapper should pass without maint file"

    # with maint file, wrapper should exit 1
    host.run("touch /var/cache/keepalived-maint")
    result = host.run("/etc/keepalived/check_wrapper_test.sh")
    assert result.rc == 1, "wrapper should fail with maint file present"

    # clean up
    host.run("rm -f /var/cache/keepalived-maint")


# --- Shellcheck: lint rendered scripts ---

def _rendered_scripts(host):
    """Every shell script the role put on this host, discovered not listed.

    A hand-maintained list rots silently: a newly rendered script is simply
    never linted while the list still reads as coverage. This scenario had
    both a dead list and two per-script tests, and `keepalived-status.sh` --
    rendered unconditionally -- was linted by neither.
    """
    found = host.run("ls -1 /etc/keepalived/*.sh")
    if found.rc != 0:
        return []
    return sorted(
        line.strip() for line in found.stdout.splitlines() if line.strip()
    )


def test_rendered_scripts_were_discovered(host):
    """Guard the discovery, which would otherwise lint nothing and pass.

    Named requirements as well as a non-empty check: a glob that finds SOME
    files but has stopped finding the ones this scenario renders would
    otherwise look healthy.
    """
    scripts = _rendered_scripts(host)
    assert scripts, (
        "no /etc/keepalived/*.sh found -- either the role's script paths "
        "moved or the discovery is broken, and this scenario is linting "
        "nothing at all"
    )
    for required in ("notify_test.sh", "check_wrapper_test.sh",
                     "keepalived-status.sh"):
        assert any(s.endswith("/" + required) for s in scripts), (
            f"{required} is not among the discovered scripts {scripts} -- "
            "the role stopped rendering it, or it moved"
        )


def test_shellcheck_rendered_scripts(host):
    """EVERY rendered script passes shellcheck, not an enumerated subset."""
    for script in _rendered_scripts(host):
        result = host.run("shellcheck -S warning %s", script)
        assert result.rc == 0, (
            f"shellcheck failed on {script}:\n"
            + result.stdout + result.stderr
        )


# --- Script functionality tests ---


def test_notify_script_handles_master(host):
    """notify script correctly processes MASTER transition."""
    result = host.run(
        "/etc/keepalived/notify_test.sh INSTANCE test MASTER"
    )
    assert result.rc == 0, (
        "notify script failed on MASTER:\n" + result.stdout + result.stderr
    )
    state = host.file("/var/run/keepalived/test")
    assert state.content_string.strip() == "leader"


def test_notify_script_handles_backup(host):
    """notify script correctly processes BACKUP transition."""
    result = host.run(
        "/etc/keepalived/notify_test.sh INSTANCE test BACKUP"
    )
    assert result.rc == 0, (
        "notify script failed on BACKUP:\n" + result.stdout + result.stderr
    )
    state = host.file("/var/run/keepalived/test")
    assert state.content_string.strip() == "failover"


def test_notify_script_handles_fault(host):
    """notify script correctly processes FAULT transition."""
    result = host.run(
        "/etc/keepalived/notify_test.sh INSTANCE test FAULT"
    )
    assert result.rc == 0, (
        "notify script failed on FAULT:\n" + result.stdout + result.stderr
    )
    state = host.file("/var/run/keepalived/test")
    assert state.content_string.strip() == "error"


def test_notify_script_rejects_invalid_state(host):
    """notify script exits non-zero on invalid state."""
    result = host.run(
        "/etc/keepalived/notify_test.sh INSTANCE test BOGUS"
    )
    assert result.rc != 0, "notify script should fail on invalid state"


def test_notify_state_file_permissions(host):
    """notify script creates state file with correct permissions."""
    host.run("/etc/keepalived/notify_test.sh INSTANCE test MASTER")
    state = host.file("/var/run/keepalived/test")
    assert state.exists
    assert state.mode == 0o644


def test_check_wrapper_without_check_script(host):
    """check wrapper exits 0 when no maint file and no user check."""
    # the wrapper execs the user check_script if set, otherwise exits 0
    result = host.run("/etc/keepalived/check_wrapper_test.sh")
    assert result.rc == 0
