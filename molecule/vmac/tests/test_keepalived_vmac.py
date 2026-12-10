"""Testinfra tests for the anxs-keepalived vmac scenario.

The VIP here carries its own virtual MAC, refreshes its gratuitous ARP on a
timer, has builtin checks and notify actions populated, a second instance
covers the nopreempt: false + preempt_delay path, and a third digs a record
type other than A.

Where it matters these tests ask the RUNNING DAEMON what it parsed, via its
SIGUSR1 data dump, rather than grepping the file we just wrote: "the text is
in the config" and "keepalived accepted the directive" are different claims.
"""
import re
import time

import pytest

CONFIG = "/etc/keepalived/keepalived.conf"
DATA_DUMP = "/tmp/keepalived.data"
STATE_DIR = "/var/run/keepalived"

VMAC = "vmac"
PREEMPT = "preempt"

VMAC_MAINT = "/var/cache/keepalived-vmac-maint"
PREEMPT_MAINT = "/var/cache/keepalived-preempt-maint"

VMAC_CHECK = "/etc/keepalived/check_builtin_vmac.sh"
TYPED_CHECK = "/etc/keepalived/check_builtin_typed.sh"

# The name instances.yml points dns_dig at, and the fixture resolver that
# serves it. The record lives in its own conf-dir file so a test can take it
# away without stopping the resolver.
DNS_CHECK_HOST = "vip-check.molecule.test"
DNS_SERVICE = "molecule-dns.service"
DNS_RECORD = "/etc/dnsmasq.d/molecule-served.conf"
DNS_RECORD_DISABLED = DNS_RECORD + ".disabled"

# The name the typed instance digs, published as TXT and nothing else. Its own
# conf-dir file again, so the TXT record can go away while the A name above
# stays served.
DNS_TXT_CHECK_HOST = "canary-check.molecule.test"
DNS_TXT_RECORD = "/etc/dnsmasq.d/molecule-served-txt.conf"
DNS_TXT_RECORD_DISABLED = DNS_TXT_RECORD + ".disabled"

GARP_REFRESH = 7
GARP_REFRESH_REPEAT = 2
PREEMPT_DELAY = 5
HIGH_PRIORITY = 200

REQUIRED_SCRIPTS = (
    "notify_vmac.sh",
    "notify_preempt.sh",
    "notify_typed.sh",
    "vmac_quiet_vmac.sh",
    "check_wrapper_vmac.sh",
    "check_wrapper_preempt.sh",
    "check_wrapper_typed.sh",
    # Rendered unconditionally by tasks/scripts.yml, so it exists on every
    # converged host in every scenario -- and was linted by nothing until
    # 2026-12-03. Adding it required deleting a dead CONF_DIR assignment from
    # its template, which was an unreferenced variable (SC2034).
    "keepalived-status.sh",
    "check_builtin_vmac.sh",
    "check_builtin_preempt.sh",
    "check_builtin_typed.sh",
    "watchdog_typed.sh",
)


def _rendered_scripts(host):
    """Every shell script the role put on this host, discovered not listed.

    A hand-maintained list rots silently: a newly rendered script is never
    linted while the list still reads as coverage. The watchdog scripts were
    exactly that case -- no scenario declared watchdog_services, so they
    were neither rendered nor missed.
    """
    found = host.run("ls -1 /etc/keepalived/*.sh")
    if found.rc != 0:
        return []
    return sorted(
        line.strip() for line in found.stdout.splitlines() if line.strip()
    )


def test_rendered_scripts_were_discovered(host):
    """Guard the discovery, which would otherwise lint nothing and pass."""
    scripts = _rendered_scripts(host)
    assert scripts, (
        "no /etc/keepalived/*.sh found -- either the role's script paths "
        "moved or the discovery is broken, and this scenario is linting "
        "nothing at all"
    )
    for required in REQUIRED_SCRIPTS:
        assert any(s.endswith("/" + required) for s in scripts), (
            f"{required} is not among the discovered scripts {scripts} -- "
            "the role stopped rendering it, or it moved"
        )


def test_retired_watchdog_artifacts_are_removed(host):
    paths = [
        "/etc/keepalived/watchdog_retired.sh",
        "/etc/systemd/system/keepalived-watchdog@retired.service",
        "/etc/systemd/system/keepalived-watchdog@retired.timer",
    ]
    for path in paths:
        assert not host.file(path).exists, path + " survived retirement"

    enabled = host.run(
        "systemctl is-enabled keepalived-watchdog@retired.timer"
    )
    assert enabled.rc != 0, "retired watchdog timer remains enabled"


WATCHDOG_INSTANCE = "typed"
WATCHDOG_SCRIPT = f"/etc/keepalived/watchdog_{WATCHDOG_INSTANCE}.sh"
WATCHDOG_SERVICE = (
    f"/etc/systemd/system/keepalived-watchdog@{WATCHDOG_INSTANCE}.service"
)
WATCHDOG_TIMER = (
    f"/etc/systemd/system/keepalived-watchdog@{WATCHDOG_INSTANCE}.timer"
)
WATCHDOG_SUBJECT = "keepalived-watchdog-subject.service"


def test_declared_watchdog_survives_the_same_retirement_sweep(host):
    """Retirement is a sweep over everything matching the artifact globs.

    With no instance declaring watchdog_services the desired set is empty,
    so every artifact is retired and the removal checks above cannot tell
    "the retired one went" from "all of them went". This is the other half.
    """
    for path in (WATCHDOG_SCRIPT, WATCHDOG_SERVICE, WATCHDOG_TIMER):
        assert host.file(path).exists, f"{path} was swept with the retired set"

    enabled = host.run(
        "systemctl is-enabled keepalived-watchdog@%s.timer",
        WATCHDOG_INSTANCE,
    )
    assert enabled.rc == 0, "declared watchdog timer was not enabled"


def test_watchdog_service_executes_the_script_for_its_own_instance(host):
    """A unit reconciling another instance's state is worse than none."""
    service = host.file(WATCHDOG_SERVICE).content_string

    assert WATCHDOG_SCRIPT in service, (
        f"{WATCHDOG_SERVICE} does not execute {WATCHDOG_SCRIPT}"
    )
    for other in ("vmac", "preempt", "retired"):
        assert f"watchdog_{other}.sh" not in service, (
            f"{WATCHDOG_SERVICE} executes the {other} script"
        )


def test_watchdog_reconciles_the_subject_service_for_a_leader(host):
    """Driven directly, not via the timer: a wall-clock wait on a timer
    firing would pass or fail with system load rather than with the
    script's behaviour."""
    host.run("systemctl stop %s", WATCHDOG_SUBJECT)
    host.run("rm -f /var/cache/keepalived-%s-maint", WATCHDOG_INSTANCE)
    state = host.run(
        "sh -c 'echo leader > " + STATE_DIR + "/%s'", WATCHDOG_INSTANCE
    )
    assert state.rc == 0, state.stderr

    run = host.run(WATCHDOG_SCRIPT)
    assert run.rc == 0, run.stderr
    assert host.service(WATCHDOG_SUBJECT).is_running, (
        "the watchdog did not start the subject service for a leader state"
    )


def test_watchdog_refuses_to_act_while_maintenance_is_declared(host):
    """The guard that stops a watchdog fighting an operator who just
    stopped something on purpose."""
    host.run("systemctl stop %s", WATCHDOG_SUBJECT)
    host.run(
        "sh -c 'echo leader > " + STATE_DIR + "/%s'", WATCHDOG_INSTANCE
    )
    marker = host.run(
        "touch /var/cache/keepalived-%s-maint", WATCHDOG_INSTANCE
    )
    assert marker.rc == 0, marker.stderr
    try:
        run = host.run(WATCHDOG_SCRIPT)
        assert run.rc == 0, run.stderr
        assert not host.service(WATCHDOG_SUBJECT).is_running, (
            "the watchdog started a service while maintenance was declared"
        )
    finally:
        host.run("rm -f /var/cache/keepalived-%s-maint", WATCHDOG_INSTANCE)


# --- helpers -------------------------------------------------------------


def _config(host):
    return host.file(CONFIG).content_string


def _instance_block(host, name):
    """Return the body of `vrrp_instance <name> { ... }` from the config.

    Two instances render into one file, so a bare `"nopreempt" in content`
    would pass on the strength of the other instance and prove nothing.
    """
    content = _config(host)
    marker = "vrrp_instance {} {{".format(name)
    assert marker in content, \
        "instance {} is missing from the rendered config".format(name)
    start = content.index(marker) + len(marker)
    depth = 1
    for idx in range(start, len(content)):
        char = content[idx]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return content[start:idx]
    raise AssertionError("unbalanced braces around instance " + name)


def _vip(host, name):
    """The VIP of an instance, read back out of the rendered config.

    Docker picks this scenario's subnet, so neither the scenario nor the tests
    can hardcode the VIPs.
    """
    block = _instance_block(host, name)
    match = re.search(r"virtual_ipaddress\s*\{\s*([0-9.]+)", block)
    assert match, "no virtual_ipaddress found for instance " + name
    return match.group(1)


def _addresses(host):
    return host.check_output("ip -o -4 addr show")


def _has_vip(host, vip):
    """Is this VIP present on any interface of this host?"""
    return _vip_interface(host, vip) is not None


def _vip_interface(host, vip):
    """The interface carrying this VIP, or None."""
    for line in _addresses(host).splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == "inet" \
                and fields[3].split("/")[0] == vip:
            return fields[1]
    return None


def _wait_for_vip(host, vip, expected, timeout=20):
    """Wait for VIP presence to match expected state."""
    for _ in range(timeout):
        if _has_vip(host, vip) == expected:
            return True
        time.sleep(1)
    return _has_vip(host, vip) == expected


def _state(host, instance):
    return host.file(STATE_DIR + "/" + instance).content_string.strip()


def _data_dump(host):
    """Make the running daemon dump its parsed configuration and return it.

    keepalived writes /tmp/keepalived.data on SIGUSR1 (signal 10, which is
    what `keepalived --signum=DATA` reports). This is the only way to see what
    the daemon actually accepted.
    """
    host.run("systemctl kill -s SIGUSR1 keepalived.service")
    for _ in range(10):
        dump = host.file(DATA_DUMP)
        if dump.exists and "VRRP Instance" in dump.content_string:
            return dump.content_string
        time.sleep(1)
    raise AssertionError("keepalived never wrote " + DATA_DUMP)


def _marker(host, name):
    """Parse a key=value record written by the side_effect stage."""
    record = host.file(STATE_DIR + "/" + name)
    assert record.exists, (
        "the side_effect stage left no {} record -- it either did not run or "
        "failed before recording".format(name)
    )
    return dict(
        line.split("=", 1)
        for line in record.content_string.strip().splitlines()
        if "=" in line
    )


def _dump_instance_block(dump, name):
    """Slice one VRRP instance out of the running daemon's data dump."""
    marker = " VRRP Instance = {}\n".format(name)
    assert marker in dump, \
        "running daemon does not know about instance " + name
    start = dump.index(marker) + len(marker)
    nxt = dump.find(" VRRP Instance = ", start)
    return dump[start:nxt if nxt != -1 else len(dump)]


def _dig(host, name, qtype="A"):
    """Query the fixture resolver directly: (dig exit status, answer)."""
    result = host.run(
        "dig +short -t %s +timeout=1 +tries=1 @127.0.0.1 %s", qtype, name
    )
    return result.rc, result.stdout.strip()


def _wait_for_resolver(host, name, served, qtype="A", timeout=15):
    """Wait until the resolver REPLIES, with or without an answer as asked.

    `served` false is not "resolver down": it is a reply that carries no
    answer, which is the state that tells an answer assertion apart from an
    exit-status one.
    """
    for _ in range(timeout):
        rc, answer = _dig(host, name, qtype)
        if rc == 0 and bool(answer) == served:
            return True
        time.sleep(1)
    return False


def _rendered_dig_query(host, script):
    """(record type, queried name) read out of a rendered built-in check.

    Parsed from the dig invocation rather than matched as a substring, so a
    type rendered against the wrong name cannot pass.
    """
    content = host.file(script).content_string
    lines = [line for line in content.splitlines() if "dig +short" in line]
    assert len(lines) == 1, \
        "expected exactly one dig invocation in {}:\n{}".format(
            script, content
        )
    match = re.search(r"-t\s+(\S+).*@127\.0\.0\.1\s+(\S+)", lines[0])
    assert match, "cannot read a query type and name from: " + lines[0]
    return match.group(1), match.group(2)


def _journal(host, tag, since):
    """Journal lines for a systemd-cat tag since a host-local timestamp."""
    result = host.run("journalctl --no-pager -t %s --since %s", tag, since)
    return result.stdout if result.rc == 0 else ""


@pytest.fixture
def resolver_without_the_check_record(host):
    """Leave the fixture resolver RUNNING but with no record for the name.

    Teardown lives in a fixture rather than a try/finally so a restore that
    fails is reported as its own error instead of replacing the failure of
    the test that used it.
    """
    host.run_expect([0], "mv %s %s", DNS_RECORD, DNS_RECORD_DISABLED)
    host.run_expect([0], "systemctl restart %s", DNS_SERVICE)
    yield
    host.run_expect([0], "mv %s %s", DNS_RECORD_DISABLED, DNS_RECORD)
    host.run_expect([0], "systemctl restart %s", DNS_SERVICE)
    assert _wait_for_resolver(host, DNS_CHECK_HOST, served=True), \
        "teardown left the fixture resolver not serving " + DNS_CHECK_HOST


@pytest.fixture
def resolver_without_the_txt_check_record(host):
    """Leave the fixture resolver RUNNING but with no TXT record to serve.

    Only the TXT record file moves, so the A name stays served and the
    resolver keeps answering for the zone.
    """
    host.run_expect([0], "mv %s %s", DNS_TXT_RECORD, DNS_TXT_RECORD_DISABLED)
    host.run_expect([0], "systemctl restart %s", DNS_SERVICE)
    yield
    host.run_expect([0], "mv %s %s", DNS_TXT_RECORD_DISABLED, DNS_TXT_RECORD)
    host.run_expect([0], "systemctl restart %s", DNS_SERVICE)
    assert _wait_for_resolver(
        host, DNS_TXT_CHECK_HOST, served=True, qtype="TXT"
    ), "teardown left the fixture resolver not serving " + DNS_TXT_CHECK_HOST


@pytest.fixture
def resolver_stopped(host):
    """Stop the fixture resolver, so 127.0.0.1:53 refuses connections."""
    host.run_expect([0], "systemctl stop %s", DNS_SERVICE)
    yield
    host.run_expect([0], "systemctl start %s", DNS_SERVICE)
    assert _wait_for_resolver(host, DNS_CHECK_HOST, served=True), \
        "teardown left the fixture resolver not serving " + DNS_CHECK_HOST


# --- the config has to be acceptable to keepalived at all ----------------


def test_keepalived_installed(host):
    """keepalived package is installed."""
    assert host.package("keepalived").is_installed


def test_keepalived_running_with_vmac_config(host):
    """keepalived is running AND enabled with the vmac config.

    A rendered directive keepalived refuses keeps the daemon down, and a daemon
    that is down holds no VIP.
    """
    svc = host.service("keepalived")
    assert svc.is_running, "keepalived is not running with use_vmac + garp refresh"
    assert svc.is_enabled, "keepalived is not enabled"


def test_rendered_config_passes_keepalived_config_test(host):
    """The config the role shipped passes keepalived's own parser."""
    result = host.run("keepalived -t -f " + CONFIG)
    assert result.rc == 0, (
        "keepalived --config-test rejected the shipped config:\n"
        + result.stdout + result.stderr
    )


def test_config_test_rejects_a_broken_config(host):
    """The validator discriminates -- otherwise the gate is theatre.

    A `keepalived -t` that returned 0 for everything would look identical in a
    passing run.
    """
    host.run(
        '/bin/sh -c "head -n 5 ' + CONFIG + ' > /tmp/ti-broken.conf"'
    )
    good = host.run("keepalived -t -f " + CONFIG)
    bad = host.run("keepalived -t -f /tmp/ti-broken.conf")
    assert good.rc == 0, "config-test failed on the good config"
    assert bad.rc != 0, (
        "config-test ACCEPTED a truncated config -- the validation gate "
        "cannot be trusted"
    )


# --- garp_master_refresh -------------------------------------------------


def test_garp_master_refresh_rendered(host):
    """garp_master_refresh renders with the configured value.

    Without it nothing re-announces the VIP's MAC while a nopreempt master
    holds it, and the upstream ARP entry expires.
    """
    block = _instance_block(host, VMAC)
    assert re.search(
        r"^\s*garp_master_refresh {}\s*$".format(GARP_REFRESH),
        block, re.M
    ), "garp_master_refresh {} missing from instance {}:\n{}".format(
        GARP_REFRESH, VMAC, block
    )


def test_garp_master_refresh_repeat_rendered(host):
    """garp_master_refresh_repeat renders with the configured value."""
    block = _instance_block(host, VMAC)
    assert re.search(
        r"^\s*garp_master_refresh_repeat {}\s*$".format(GARP_REFRESH_REPEAT),
        block, re.M
    ), "garp_master_refresh_repeat missing from instance " + VMAC


def test_garp_master_refresh_absent_on_instance_that_omits_it(host):
    """An instance that does not set it gets nothing rendered.

    Asserted against a second instance in the SAME file, so a template that
    emitted a default cannot hide behind the instance that does set it.
    """
    block = _instance_block(host, PREEMPT)
    assert "garp_master_refresh" not in block, (
        "garp_master_refresh leaked into instance {} which never set it:\n{}"
        .format(PREEMPT, block)
    )


def test_garp_master_refresh_accepted_by_running_daemon(host):
    """The RUNNING daemon reports the refresh timer we configured.

    keepalived is lenient: a value it dislikes is logged as "ignoring" and the
    daemon starts anyway, silently without the refresh.
    """
    dump = _data_dump(host)
    block = _dump_instance_block(dump, VMAC)
    assert "Gratuitous ARP refresh = {}".format(GARP_REFRESH) in block, (
        "running daemon did not accept garp_master_refresh {}:\n{}".format(
            GARP_REFRESH, block
        )
    )
    assert "Gratuitous ARP refresh repeat = {}".format(
        GARP_REFRESH_REPEAT) in block, (
        "running daemon did not accept garp_master_refresh_repeat"
    )


def test_running_daemon_has_no_refresh_where_unset(host):
    """The instance that omits the directive runs with the refresh off."""
    dump = _data_dump(host)
    block = _dump_instance_block(dump, PREEMPT)
    assert "Gratuitous ARP refresh = 0" in block, (
        "instance {} should be running with no ARP refresh:\n{}".format(
            PREEMPT, block
        )
    )


# --- use_vmac / vmac_xmit_base ------------------------------------------


def test_use_vmac_and_xmit_base_rendered(host):
    """use_vmac and vmac_xmit_base render when enabled."""
    block = _instance_block(host, VMAC)
    assert re.search(r"^\s*use_vmac\s*$", block, re.M), \
        "use_vmac missing from instance " + VMAC
    assert re.search(r"^\s*vmac_xmit_base\s*$", block, re.M), \
        "vmac_xmit_base missing from instance " + VMAC


def test_use_vmac_absent_where_disabled(host):
    """The instance with use_vmac false gets neither directive."""
    block = _instance_block(host, PREEMPT)
    assert "use_vmac" not in block, \
        "use_vmac leaked into instance " + PREEMPT
    assert "vmac_xmit_base" not in block, \
        "vmac_xmit_base leaked into instance " + PREEMPT


def test_use_vmac_accepted_by_running_daemon(host):
    """The running daemon built the macvlan and transmits on the base i/f."""
    dump = _data_dump(host)
    block = _dump_instance_block(dump, VMAC)
    assert "Use VMAC" in block, \
        "running daemon is not using a virtual MAC:\n" + block
    assert "xmit_base = true" in block, \
        "running daemon is not transmitting on the base interface"


# --- nopreempt / preempt_delay ------------------------------------------


def test_nopreempt_rendered_without_preempt_delay(host):
    """nopreempt renders, and preempt_delay does not, on the vmac instance."""
    block = _instance_block(host, VMAC)
    assert re.search(r"^\s*nopreempt\s*$", block, re.M), \
        "nopreempt missing from instance " + VMAC
    assert "preempt_delay" not in block, \
        "preempt_delay must not be rendered alongside nopreempt"


def test_preempt_delay_rendered_when_nopreempt_false(host):
    """preempt_delay renders when nopreempt is false."""
    block = _instance_block(host, PREEMPT)
    assert re.search(
        r"^\s*preempt_delay {}\s*$".format(PREEMPT_DELAY), block, re.M
    ), "preempt_delay {} missing from instance {}:\n{}".format(
        PREEMPT_DELAY, PREEMPT, block
    )
    assert not re.search(r"^\s*nopreempt\s*$", block, re.M), \
        "nopreempt must not be rendered when the instance sets it false"


def test_preempt_settings_accepted_by_running_daemon(host):
    """The running daemon reports preemption enabled with our delay."""
    dump = _data_dump(host)
    preempt_block = _dump_instance_block(dump, PREEMPT)
    vmac_block = _dump_instance_block(dump, VMAC)
    assert "Preempt = enabled" in preempt_block, \
        "instance {} should be preemptive:\n{}".format(PREEMPT, preempt_block)
    assert "Preempt delay = {} secs".format(PREEMPT_DELAY) in preempt_block, \
        "running daemon did not accept preempt_delay"
    assert "Preempt = disabled" in vmac_block, \
        "instance {} should be non-preemptive".format(VMAC)


# --- builtin_checks ------------------------------------------------------


def test_builtin_check_script_rendered(host):
    """builtin_checks render into a deployed check script when populated."""
    script = host.file("/etc/keepalived/check_builtin_vmac.sh")
    assert script.exists, "no builtin check script deployed for " + VMAC
    assert oct(script.mode) == "0o770"
    content = script.content_string
    assert DNS_CHECK_HOST in content, \
        "dns_dig_host did not render into the builtin check"
    assert "dig" in content, "dns_dig check did not render"
    assert "http://127.0.0.1:8080/health" in content, \
        "http_health_url did not render into the builtin check"
    assert "curl" in content, "http_health check did not render"


def test_dns_check_renders_the_requested_record_type(host):
    """Each instance's DNS check digs its own record type.

    The types here are only load-bearing in company with the behavioural
    tests below: the typed check passes against a name that has no A record,
    which a wrong type could not do. The pair also shows the type is applied
    per instance -- the instance that sets none keeps dig's own default.
    """
    typed = _rendered_dig_query(host, TYPED_CHECK)
    vmac = _rendered_dig_query(host, VMAC_CHECK)
    assert typed == ("TXT", DNS_TXT_CHECK_HOST), (
        "the typed instance asked for TXT against {} and got {} rendered"
        .format(DNS_TXT_CHECK_HOST, typed)
    )
    assert vmac == ("A", DNS_CHECK_HOST), (
        "the instance that sets no dns_dig_type must still dig A against {}, "
        "or the default changed under consumers who never set it: {}".format(
            DNS_CHECK_HOST, vmac
        )
    )


def test_builtin_check_runs_and_passes(host):
    """The rendered builtin check actually works, not just parses."""
    result = host.run("/etc/keepalived/check_builtin_preempt.sh")
    assert result.rc == 0, (
        "builtin HTTP checks failed against healthy endpoints:\n"
        + result.stdout + result.stderr
    )


def test_each_builtin_http_dependency_gates_eligibility(host):
    """One failed endpoint fails the combined check while its peer is healthy."""
    endpoint = "/var/www/molecule-health/haproxy"
    disabled = endpoint + ".disabled"
    host.run_expect([0], "mv %s %s", endpoint, disabled)
    try:
        result = host.run("/etc/keepalived/check_builtin_preempt.sh")
        assert result.rc == 1, (
            "combined HTTP check passed with one dependency missing:\n"
            + result.stdout + result.stderr
        )
    finally:
        host.run_expect([0], "mv %s %s", disabled, endpoint)


def test_builtin_http_check_rejects_a_stalled_body_after_200(host):
    host.run_expect([0], TYPED_CHECK)
    marker = "/run/molecule-health-stall"
    host.run_expect([0], "touch %s", marker)
    try:
        result = host.run("timeout 10s %s", TYPED_CHECK)
        assert result.rc == 1, result.stdout + result.stderr
        journal = host.check_output(
            "journalctl --sync && journalctl -q -t keepalived_typed -n 1 -o cat"
        )
        assert "check=http result=failed reason=deadline" in journal
        assert "url=http://health.molecule.invalid:8080/bounded" in journal
        assert "status=200" in journal
    finally:
        host.run_expect([0], "rm -f %s", marker)


def test_dns_check_passes_when_the_resolver_serves_the_name(host):
    """The DNS subcheck passes against a resolver that answers for the name.

    The vmac instance names no check_script, so this script is not tracked by
    keepalived and running it by hand cannot disturb VRRP.
    """
    assert _wait_for_resolver(host, DNS_CHECK_HOST, served=True), (
        "fixture resolver never answered for {} -- without the positive "
        "direction the failure case below proves nothing".format(
            DNS_CHECK_HOST
        )
    )
    result = host.run(VMAC_CHECK)
    assert result.rc == 0, (
        "builtin check failed while {} resolves and the health endpoint is "
        "up:\n{}{}".format(DNS_CHECK_HOST, result.stdout, result.stderr)
    )


def test_dns_check_fails_when_the_resolver_does_not_serve_the_name(
        host, resolver_without_the_check_record):
    """A resolver that REPLIES but has no record must fail the check.

    dig exits 0 on NXDOMAIN, because getting a reply is all its exit status
    reports. So a check built on that exit status passes here and says nothing
    about whether the name resolved. The resolver stays up throughout -- the
    dig below asserts that -- so an answer is the only difference between this
    and the passing case above.
    """
    assert _wait_for_resolver(host, DNS_CHECK_HOST, served=False), (
        "the fixture resolver did not come back answering with no record "
        "for " + DNS_CHECK_HOST
    )
    rc, answer = _dig(host, DNS_CHECK_HOST)
    assert rc == 0 and answer == "", (
        "this case only means something while the resolver still REPLIES; a "
        "resolver that was down would fail any check: dig rc={} answer={!r}"
        .format(rc, answer)
    )

    since = host.check_output("date '+%Y-%m-%d %H:%M:%S'")
    result = host.run(VMAC_CHECK)
    assert result.rc == 1, (
        "the builtin DNS check PASSED against a resolver holding no record "
        "for {} -- it is asserting dig's exit status, which is 0 on NXDOMAIN, "
        "rather than an answer:\n{}{}".format(
            DNS_CHECK_HOST, result.stdout, result.stderr
        )
    )

    # Probe first: if journald is not usable in this container, asserting on
    # the check's log line would measure the journal rather than the check.
    tag = "keepalived_" + VMAC
    host.run("printf 'journal probe\\n' | systemd-cat -p info -t %s", tag)
    time.sleep(1)
    logged = _journal(host, tag, since)
    if "journal probe" in logged:
        assert "check=dns result=failed reason=no_answer" in logged
        assert "name=" + DNS_CHECK_HOST in logged, (
            "the check exited 1 without logging the DNS failure, so nothing "
            "says WHICH subcheck faulted:\n" + logged
        )


def test_dns_check_fails_when_no_resolver_answers(host, resolver_stopped):
    """An unreachable resolver fails the check as well.

    dig reports "no servers could be reached" on STDOUT, so a check that
    captured its output without discarding those diagnostic lines would read
    them as an answer and pass with nothing listening at all.
    """
    rc, output = _dig(host, DNS_CHECK_HOST)
    assert rc != 0, (
        "the fixture resolver is still answering, so this case was never set "
        "up: dig rc={} output={!r}".format(rc, output)
    )
    result = host.run(VMAC_CHECK)
    assert result.rc == 1, (
        "the builtin DNS check PASSED with nothing listening on "
        "127.0.0.1:53:\n{}{}".format(result.stdout, result.stderr)
    )


def test_typed_dns_check_passes_against_a_txt_only_name(host):
    """The falsification for dns_dig_type: a check that dug A cannot pass.

    canary-check.molecule.test publishes a TXT record and no A record, and
    the fixture resolver is authoritative for the zone with no forwarder, so
    an A query for it gets a reply carrying no answer -- and the check fails
    on an empty answer. A pass here can only mean -t TXT reached dig.

    The typed instance names no check_script either, so running its script by
    hand cannot disturb VRRP.
    """
    assert _wait_for_resolver(
        host, DNS_TXT_CHECK_HOST, served=True, qtype="TXT"
    ), (
        "the fixture resolver never answered TXT for {} -- the check below "
        "would then fail for want of a record rather than for the query "
        "type".format(DNS_TXT_CHECK_HOST)
    )
    rc, answer = _dig(host, DNS_TXT_CHECK_HOST, "A")
    assert rc == 0 and answer == "", (
        "{} answers A as well, so a check that ignored dns_dig_type would "
        "pass below too and this test would prove nothing: dig rc={} "
        "answer={!r}".format(DNS_TXT_CHECK_HOST, rc, answer)
    )

    result = host.run(TYPED_CHECK)
    assert result.rc == 0, (
        "the typed built-in check FAILED while {} serves the TXT record it "
        "asks for, so the check queried some other record type:\n{}{}".format(
            DNS_TXT_CHECK_HOST, result.stdout, result.stderr
        )
    )


def test_the_check_names_each_serve_exactly_one_record_type(host):
    """Neither check name answers the other's record type.

    The typed test above is a falsification only while this holds: if the TXT
    name ever gained an A record, a role that ignored dns_dig_type would pass
    it. This is what catches that.
    """
    for name, qtype in ((DNS_TXT_CHECK_HOST, "A"), (DNS_CHECK_HOST, "TXT")):
        rc, answer = _dig(host, name, qtype)
        assert rc == 0, (
            "the fixture resolver did not reply to a {} query for {}, so an "
            "empty answer could not tell a missing record from a missing "
            "resolver: dig rc={}".format(qtype, name, rc)
        )
        assert answer == "", (
            "{} now answers {} too -- the single-type fixture is what makes "
            "the typed check a falsification, and this answer removes "
            "it: {!r}".format(name, qtype, answer)
        )


def test_typed_dns_check_fails_when_the_txt_record_is_gone(
        host, resolver_without_the_txt_check_record):
    """A resolver that REPLIES but holds no TXT record must fail the check.

    The resolver stays up throughout -- the dig below asserts that -- so the
    missing answer is the only difference from the passing case above.
    """
    assert _wait_for_resolver(
        host, DNS_TXT_CHECK_HOST, served=False, qtype="TXT"
    ), (
        "the fixture resolver did not come back answering with no TXT record "
        "for " + DNS_TXT_CHECK_HOST
    )
    rc, answer = _dig(host, DNS_TXT_CHECK_HOST, "TXT")
    assert rc == 0 and answer == "", (
        "this case only means something while the resolver still REPLIES; a "
        "resolver that was down would fail any check: dig rc={} answer={!r}"
        .format(rc, answer)
    )

    result = host.run(TYPED_CHECK)
    assert result.rc == 1, (
        "the typed built-in check PASSED against a resolver holding no TXT "
        "record for {} -- it is asserting dig's exit status, which is 0 on "
        "NXDOMAIN, rather than an answer:\n{}{}".format(
            DNS_TXT_CHECK_HOST, result.stdout, result.stderr
        )
    )


def test_builtin_check_wired_as_tracked_script(host):
    """An instance with check_script set tracks it through the wrapper."""
    block = _instance_block(host, PREEMPT)
    assert "track_script" in block, \
        "instance {} has no track_script block".format(PREEMPT)
    wrapper = host.file("/etc/keepalived/check_wrapper_preempt.sh")
    assert "exec /etc/keepalived/check_builtin_preempt.sh" in \
        wrapper.content_string, \
        "the wrapper does not exec the builtin check it was pointed at"


def test_builtin_check_honours_maintenance(host):
    """The builtin check fails while the maint file exists."""
    host.run("touch " + PREEMPT_MAINT)
    try:
        result = host.run("/etc/keepalived/check_builtin_preempt.sh")
        assert result.rc == 1, \
            "builtin check ignored the maintenance file"
    finally:
        host.run("rm -f " + PREEMPT_MAINT)


# --- notify_actions ------------------------------------------------------


def test_notify_actions_rendered(host):
    """Populated notify_actions render into the notify script."""
    content = host.file("/etc/keepalived/notify_vmac.sh").content_string
    assert "touch /var/run/keepalived/vmac_master_action" in content, \
        "master notify_actions did not render"
    assert "touch /var/run/keepalived/vmac_backup_action" in content, \
        "backup notify_actions did not render"
    assert "touch /var/run/keepalived/vmac_fault_action" in content, \
        "fault notify_actions did not render"
    assert 'if [ "$TARGET_STATE" == "MASTER" ]' in content, \
        "notify actions are not gated on the target state"


# --- the VIP, under a virtual MAC ---------------------------------------


def _wait_for_consistent_state(host, instance, vip, timeout=25):
    """Wait until the state file and VIP ownership agree."""
    for _ in range(timeout):
        if (_state(host, instance) == "leader") == _has_vip(host, vip):
            return True
        time.sleep(1)
    return (_state(host, instance) == "leader") == _has_vip(host, vip)


def test_vmac_vip_converged(host):
    """Exactly the leader owns the vmac VIP, and reports itself leader."""
    vip = _vip(host, VMAC)
    assert _wait_for_consistent_state(host, VMAC, vip), (
        "state file says {!r} but VIP {} presence is {}".format(
            _state(host, VMAC), vip, _has_vip(host, vip)
        )
    )
    if _has_vip(host, vip):
        assert _state(host, VMAC) == "leader", \
            "VIP owner should report leader state"
    else:
        assert _state(host, VMAC) == "failover", (
            "node without the VIP should report failover, not {!r}".format(
                _state(host, VMAC)
            )
        )


def test_vmac_vip_lives_on_the_virtual_mac_interface(host):
    """The VIP is carried on the macvlan child, not on the base interface.

    This is why the ARP refresh matters: the VIP answers from its own MAC,
    which nothing refreshes between VRRP transitions.
    """
    vip = _vip(host, VMAC)
    if not _has_vip(host, vip):
        return
    iface = _vip_interface(host, vip)
    assert iface is not None
    assert iface != "eth0", (
        "VIP {} is on the base interface {} -- use_vmac did not take effect"
        .format(vip, iface)
    )
    link = host.check_output("ip -o link show " + iface)
    assert "00:00:5e:00:01:" in link, (
        "{} does not carry a VRRP virtual MAC: {}".format(iface, link)
    )


def test_preempt_vip_converged(host):
    """The non-vmac instance converges too, on the base interface."""
    vip = _vip(host, PREEMPT)
    assert _wait_for_consistent_state(host, PREEMPT, vip), (
        "instance {} state file ({!r}) and VIP ownership ({}) disagree".format(
            PREEMPT, _state(host, PREEMPT), _has_vip(host, vip)
        )
    )
    if _has_vip(host, vip):
        assert _vip_interface(host, vip) == "eth0", \
            "instance with use_vmac false should hold its VIP on eth0"


# --- the virtual MAC stays quiet while BACKUP ----------------------------


def _vmac_interface(host):
    """The macvlan keepalived creates for the vmac instance, from its VRID."""
    match = re.search(
        r"virtual_router_id\s+(\d+)", _instance_block(host, VMAC)
    )
    assert match, "no virtual_router_id rendered for instance " + VMAC
    return "vrrp." + match.group(1)


def _quiet_chain(host):
    return host.run("nft list chain inet anxs_keepalived quiet_" + VMAC)


def test_nftables_installed_where_quieting_is_enabled(host):
    """The quiet helper needs nft, so the role installs it."""
    assert host.package("nftables").is_installed


def test_quiet_helper_rendered_only_where_enabled(host):
    """vmac_quiet_backup renders a helper and wires it into notify; the
    instance without it gets neither."""
    assert host.file("/etc/keepalived/vmac_quiet_vmac.sh").exists
    assert not host.file("/etc/keepalived/vmac_quiet_preempt.sh").exists
    notify_vmac = host.file("/etc/keepalived/notify_vmac.sh").content_string
    notify_preempt = host.file(
        "/etc/keepalived/notify_preempt.sh"
    ).content_string
    assert "vmac_quiet_vmac.sh" in notify_vmac, \
        "notify_vmac.sh does not invoke the quiet helper"
    assert "vmac_quiet" not in notify_preempt, \
        "the quiet helper leaked into an instance that did not enable it"


def test_virtual_mac_is_quiet_on_the_backup_and_open_on_the_master(host):
    """BACKUP: no MULTICAST flag and an egress drop on vrrp.<vrid>.
    MASTER: MULTICAST flag present and the chain empty.

    Decided from this node's own VIP ownership, so it holds whichever node
    pytest happens to be visiting.
    """
    vip = _vip(host, VMAC)
    assert _wait_for_consistent_state(host, VMAC, vip), (
        "state file says {!r} but VIP {} presence is {}".format(
            _state(host, VMAC), vip, _has_vip(host, vip)
        )
    )
    iface = _vmac_interface(host)
    link = host.check_output("ip -d -o link show dev " + iface)
    chain = _quiet_chain(host)
    assert chain.rc == 0, (
        "the quiet chain is missing:\n" + chain.stdout + chain.stderr
    )
    drop = re.search(
        r'oifname "{}".*drop'.format(re.escape(iface)), chain.stdout
    )
    if _has_vip(host, vip):
        assert "MULTICAST" in link, \
            "the master's {} lost its multicast flag: {}".format(iface, link)
        assert drop is None, \
            "the master still drops its own VIP egress:\n" + chain.stdout
    else:
        assert "MULTICAST" not in link, \
            "the backup's {} still has multicast on: {}".format(iface, link)
        assert drop is not None, (
            "the backup has no egress drop for {}:\n{}".format(
                iface, chain.stdout
            )
        )


def test_quieting_was_proven_on_the_wire(host):
    """Read back from the side_effect stage: with quieting lifted the master
    saw the backup's multicast under the virtual MAC (so the instrument
    works); with quieting applied the same send put nothing on the wire.

    On the backup the same records show the frames were either refused by
    the kernel or counted by the drop rule.
    """
    control = _marker(host, "vmac_leak_control")
    quiet = _marker(host, "vmac_leak_quiet")
    if control["is_master"] == "True":
        assert int(control["frames_seen"]) >= 1, (
            "control phase saw no virtual-MAC frames, so the capture or the "
            "sender is broken and the quiet result below would be "
            "theatre: " + str(control)
        )
        assert int(quiet["frames_seen"]) == 0, (
            "a quieted backup still put frames on the wire under the "
            "virtual MAC: " + str(quiet)
        )
        return
    sent_control = re.search(r"sent=(\d+)", control["sender_result"])
    assert sent_control and int(sent_control.group(1)) >= 1, \
        "the control send never left the socket: " + str(control)
    sent_quiet = int(re.search(r"sent=(\d+)", quiet["sender_result"]).group(1))
    before = int(quiet["counter_before"] or 0)
    after = int(quiet["counter_after"] or 0)
    assert sent_quiet == 0 or after - before >= sent_quiet, (
        "frames left the socket on the quieted backup without being "
        "dropped: " + str(quiet)
    )


# --- failover, under a virtual MAC --------------------------------------
# These mutate state: keep them after the convergence tests, and keep the
# manual notify-script invocations last of all.


def _is_high_priority(host):
    """Is this the higher-priority node for the vmac instance?"""
    return bool(re.search(
        r"^\s*priority {}\s*$".format(HIGH_PRIORITY),
        _instance_block(host, VMAC), re.M
    ))


def test_vmac_maintenance_failover_cycle(host):
    """Drain the vmac master, watch the VIP move, and watch it NOT come back.

    Runs on the HIGHER-priority node: a recovered node that outranks the
    current master must still not trigger a second cutover. The side_effect
    stage hands the VIP here deliberately, because pytest groups tests by host
    and one that acts only "if I happen to hold the VIP" would skip quietly.
    """
    if not _is_high_priority(host):
        return

    vip = _vip(host, VMAC)
    assert _wait_for_vip(host, vip, True, timeout=25), (
        "the priority {} node should hold {} -- the side_effect stage hands "
        "it over with a deliberate drain before verify runs".format(
            HIGH_PRIORITY, vip
        )
    )

    host.run("touch " + VMAC_MAINT)
    assert _wait_for_vip(host, vip, False, timeout=20), \
        "VIP should leave the master once the maint file exists"

    host.run("rm -f " + VMAC_MAINT)
    time.sleep(12)
    assert not _has_vip(host, vip), (
        "the priority {} node took {} back on recovery despite nopreempt -- "
        "that is the second cutover nopreempt exists to prevent".format(
            HIGH_PRIORITY, vip
        )
    )
    assert _state(host, VMAC) == "failover", \
        "the recovered node should report failover, not leader"


def test_vip_was_acquired_on_a_virtual_mac_interface(host):
    """A vmac VIP can be ACQUIRED on failover, not just held from startup.

    Read back from the side_effect stage rather than measured live: which host
    holds the VIP at verify time depends on pytest's host ordering, so a live
    check would be a coin flip dressed up as a test.
    """
    fields = _marker(host, "vip_handoff")
    if fields["held_vip_before_drain"] != "True":
        return
    assert fields["vip_iface_before_drain"] not in ("none", "eth0"), (
        "this node acquired the VIP on interface {!r} -- a vmac VIP must "
        "land on the macvlan child, not the base interface".format(
            fields["vip_iface_before_drain"]
        )
    )


# --- evidence recorded by the side_effect stage -------------------------


def test_bad_config_was_refused_not_shipped(host):
    """A config with an invalid directive value never reached disk.

    Reads back the side_effect stage's re-run with one invalid value: the gate
    fired, the previous config was untouched, keepalived was never restarted.
    """
    record = host.file(STATE_DIR + "/bad_config_refused")
    assert record.exists, \
        "the side_effect stage did not record a bad-config refusal"
    content = record.content_string
    assert "gate_fired=True" in content, \
        "the validation gate did not fire:\n" + content
    assert "config_unchanged=True" in content, \
        "the rejected config reached disk:\n" + content
    assert "service_unchanged=True" in content, \
        "keepalived was restarted despite the rejected config:\n" + content
    assert "garp_master_refresh" in content, \
        "the failure did not quote keepalived's own diagnostics:\n" + content


def test_single_node_restart_blast_radius(host):
    """Converging one node at a time stays inside its measured budget.

    Peer's vantage point only: the restarted node's own view is distorted by
    keepalived rebuilding the nftables rules that come with use_vmac.
    """
    budgets = {"backup_restart": 1.0, "master_restart": 15.0}
    seen = 0
    for phase, budget in budgets.items():
        fields = _marker(host, "vip_gap_" + phase)
        if fields["restarted_here"] == "True":
            continue
        seen += 1
        assert int(fields["samples"]) > 50, \
            "probe for {} barely sampled: {}".format(phase, fields)
        assert float(fields["gap_seconds"]) <= budget, (
            "VIP was unreachable for {}s during {}, budget {}s".format(
                fields["gap_seconds"], phase, budget
            )
        )
        assert fields["final_sample"].endswith("up"), \
            "VIP never came back after " + phase
    assert seen > 0, \
        "this host was restarted in every phase, so nothing was measured"


def test_deliberate_drain_returned_the_vip_to_the_higher_priority_node(host):
    """A deliberate drain is how the VIP gets back to the preferred node.

    With nopreempt a restarted master does NOT take its VIP back, so moving it
    is an operator action. This also establishes the known VIP owner the
    failover-cycle test above depends on, so a wrong owner fails here loudly
    instead of skipping that test quietly.
    """
    fields = _marker(host, "vip_handoff")
    assert fields["owner_is_high_priority"] == "True", (
        "after the deliberate drain the VIP is not on the higher-priority "
        "node: " + str(fields)
    )


# --- destructive: manual script invocation ------------------------------
# These overwrite the state files, so they go last.


def test_notify_actions_execute_on_transition(host):
    """The rendered notify actions actually run on a transition.

    Leaves "error" in the instance state file and, on an instance with
    vmac_quiet_backup, quiets the virtual MAC exactly as a real transition
    would, so it must run after every test that reads either.
    """
    host.run("rm -f " + STATE_DIR + "/vmac_fault_action")
    result = host.run("/etc/keepalived/notify_vmac.sh INSTANCE vmac FAULT")
    assert result.rc == 0, (
        "notify script failed on FAULT:\n" + result.stdout + result.stderr
    )
    assert host.file(STATE_DIR + "/vmac_fault_action").exists, \
        "the fault notify_action did not run"
    assert _state(host, VMAC) == "error"


def test_notify_master_action_executes(host):
    """The master notify action runs too, and writes its marker."""
    host.run("rm -f " + STATE_DIR + "/vmac_master_action")
    result = host.run("/etc/keepalived/notify_vmac.sh INSTANCE vmac MASTER")
    assert result.rc == 0, (
        "notify script failed on MASTER:\n" + result.stdout + result.stderr
    )
    assert host.file(STATE_DIR + "/vmac_master_action").exists, \
        "the master notify_action did not run"
    assert _state(host, VMAC) == "leader"


# --- rendered scripts must be clean -------------------------------------


def test_shellcheck_rendered_scripts(host):
    """Every script this scenario renders passes shellcheck."""
    failures = []
    for script in _rendered_scripts(host):
        assert host.file(script).exists, "missing rendered script " + script
        result = host.run("shellcheck -S warning " + script)
        if result.rc != 0:
            failures.append(script + ":\n" + result.stdout + result.stderr)
    assert not failures, "shellcheck failed:\n" + "\n".join(failures)
