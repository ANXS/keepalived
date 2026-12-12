## [ANXS](https://github.com/ANXS) - keepalived

[![CI Status](https://img.shields.io/github/actions/workflow/status/anxs/keepalived/ci.yml)](https://github.com/ANXS/keepalived/actions/workflows/ci.yml)
[![Maintenance](https://img.shields.io/maintenance/yes/2026.svg)](https://github.com/ANXS/keepalived)
[![Ansible Role](https://img.shields.io/ansible/role/d/anxs/keepalived)](https://galaxy.ansible.com/ui/standalone/roles/ANXS/keepalived/)
[![License](https://img.shields.io/github/license/ANXS/keepalived)](https://github.com/ANXS/keepalived/blob/master/LICENSE)

Ansible role for keepalived VRRP management. Supports multiple VRRP instances with independent failover, pluggable health check scripts, first-class maintenance mode, unicast peers for environments without multicast, and systemd timer-based service watchdogs.

## Requirements & Dependencies

* Ansible 2.14 or higher.
* Debian 12+ or Ubuntu 20.04+.
* `ansible.posix` collection (for the `sysctl` module).
* `nftables` is installed by the role on hosts whose instances set `vmac_quiet_backup`.

## Variables

Some commonly adjusted variables. See [`defaults/main.yml`](https://github.com/ANXS/keepalived/blob/master/defaults/main.yml) for the full set.

* `keepalived_instances` (default `[]`) is the list of VRRP instance definitions. Each entry specifies `name`, `interface`, `router_id`, `priority`, `vip`, plus optional health check, notify action, unicast peer, and watchdog settings.
* `keepalived_check_scripts` (default `[]`) is a list of user-provided check script templates to render into the keepalived config directory.
* `keepalived_validate_config` (default `true`) runs the rendered config through keepalived's own parser before it may replace the live file, and again before any restart. A config that fails never reaches `/etc/keepalived`, nothing is restarted, and the play fails with keepalived's own diagnostics. `keepalived_config_test_cmd` (default `keepalived -t -f %s`) is the command used, where `%s` is the file under test.
* Per-instance `garp_master_refresh` (and `garp_master_refresh_repeat`) re-sends gratuitous ARP for the VIP every N seconds while this node is master. keepalived GARPs only on a VRRP transition, so with `use_vmac` and `nopreempt` nothing refreshes the upstream IP-to-MAC mapping and the VIP black-holes once it ages out of the gateway's ARP cache. Set it well below the shortest upstream ARP cache timeout. Both keys are unset by default and render nothing unless set.
* Per-instance `vmac_quiet_backup` keeps a `use_vmac` node silent on its virtual MAC interface while it is not master. keepalived leaves `vrrp.<router_id>` up in BACKUP, so any process that enumerates interfaces -- UPnP/SSDP or mDNS discovery, a kernel IGMP join -- transmits from it under the VIP's MAC, and every switch between the nodes re-learns that MAC on the backup's port and black-holes the VIP until the master transmits again. While BACKUP or FAULT the role drops every frame leaving the interface (an nftables chain in its own `inet anxs_keepalived` table, untouched by firewall-manager reloads) and clears the interface's multicast flag; MASTER restores both. Requires `vmac_xmit_base` (the default) so VRRP itself never needs the interface in BACKUP. Default off.
* Per-instance `builtin_checks` (DNS dig and HTTP health) lets instances opt into common health checks without shipping a custom script. The legacy `http_health` scalar remains supported. `http_health_checks` accepts multiple endpoints with per-endpoint redirect, expected status, deadlines, CA, and client-certificate settings. Every endpoint must pass.
* `keepalived_require_builtin_checks_pass` (default `false`) decides whether built-in check verification reports or enforces. The exit code of every rendered built-in check is always reported. With the switch on, the role refuses to converge when a rendered check does not pass, and also when an instance declares `builtin_checks` without naming the rendered script in `check_script` -- keepalived executes only the script named there, so an untracked built-in check is written to disk and never run. Both refusals stay off by default: a host whose dependency is genuinely down should still be able to converge, and rendering a check without tracking it is a legitimate shape until the switch says these checks gate VRRP.
* HTTP checks use `connect_timeout` for connection setup (default 0.2 seconds) and `max_time` for the complete request, including any redirects and response body (default 0.5 seconds). The earlier `timeout` key remains a connection-timeout alias when `connect_timeout` is unset. A per-endpoint `resolve` value in curl's `host:port:address` format keeps a direct check on a chosen address while preserving TLS hostname verification.
* DNS checks make one local query and require an answer. `dns_dig_timeout` controls dig's attempt (default 1 second), and the optional `dns_dig_max_time` bounds the whole operation (defaults to the same value). Allow time for process cleanup and journal reporting when choosing deadlines. The sum of the checks' deadlines plus margin must fit within the script's `check_timeout` and `check_interval`. Failed checks and checks taking at least `slow_check_ms` (default 200) report their target, result, reason, and duration to the journal.
* Per-instance `maint_file` enables a check wrapper that forces FAULT when the file exists, for graceful maintenance drains.
* Per-instance `nopreempt` retains the current healthy master after failover instead of allowing a recovered higher-priority peer to trigger a second cutover. Instances using it must start in `BACKUP`.
* Per-instance `watchdog_services` plus `watchdog_interval` deploys a systemd timer that reconciles service state against the current VRRP state.

## Testing

Tests use [Molecule](https://github.com/ansible/molecule) with Docker and [Testinfra](https://testinfra.readthedocs.io/). Run the full suite with `make test`, or target a specific platform (e.g. `make test-debian12`). Scenarios spin up two containers with unicast VRRP so real failover can be exercised.

There are two scenarios:

* `molecule/default` covers the simple shape: one instance, `use_vmac: false`, no builtin checks, no notify actions. It verifies package installation and sysctl, config rendering, notify script state transitions and state-file handling, check wrapper maintenance-mode logic, VIP convergence (master holds the VIP, backup does not), maintenance-triggered failover and preemption recovery, and idempotence. It also asserts the optional directives are ABSENT when unset, which keeps the rendered config byte-identical for consumers that do not use them. Runs across Debian 12/13 and Ubuntu 20.04/22.04/24.04.
* `molecule/vmac` (`make test-vmac`) covers `use_vmac` with `vmac_xmit_base`, `garp_master_refresh`, populated `builtin_checks` and `notify_actions`, plus a second instance on the `nopreempt: false` + `preempt_delay` path. It asks the running daemon what it actually parsed (via its SIGUSR1 data dump) rather than trusting the rendered text, proves an invalid config is refused rather than shipped (the previous config stays on disk and keepalived is not restarted), proves that with `keepalived_require_builtin_checks_pass` on the role refuses an instance whose built-in check is rendered but not named in `check_script`, and measures how long the VIP is unreachable when keepalived is restarted on one node at a time. It also proves `vmac_quiet_backup` on the wire: with quieting lifted, the master's uplink sees the backup's multicast arrive under the virtual MAC; with quieting applied, the same send produces no frame.

## Note on AI Usage

This project has been developed with AI assistance. Contributions making use of AI generated content are welcome, however they _must_ be human reviewed prior to submission as pull requests, or issues. All contributors must be able to fully explain and defend any AI generated code, documentation, issues, or tests they submit. Contributions making use of AI must have this explicitly declared in the pull request or issue. This also applies to utilization of AI for reviewing of pull requests.

## Feedback, bug-reports, requests, ...

Are [welcome](https://github.com/ANXS/keepalived/issues)!
