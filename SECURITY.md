# Security policy

## Supported versions

| Version | Supported |
| :--- | :--- |
| `1.0.x` | yes |
| `0.2.x` | security fixes only |
| `0.1.x` | security fixes only |
| older | no |

## Reporting a vulnerability

Open a private GitHub security advisory:
<https://github.com/DenisZakharov2/autonomous-sw-factory/security/advisories/new>

Do not post secrets, tokens or customer data in a public issue.

Include:

- version and Python version;
- a minimal reproduction;
- whether the issue is in the engine, a template/schema, or a third-party skill;
- expected and actual behavior.

## Scope

In scope:

- path traversal or writes outside `runs/`;
- journal forgery, truncation or `PASS` spoofing;
- quarantine bypass (incomplete scan installed, lock hash bypass);
- secret leakage into artifacts or logs;
- command injection through artifact paths or run ids;
- writing the control plane from inside a runtime executor despite the
  `bwrap` sandbox.

Out of scope:

- a hostile root user on the host;
- a model that ignores its role card without any engine bypass;
- vulnerabilities in third-party skills themselves (report upstream; the
  quarantine gate is our control);
- the unsigned hash chain being rewritable by a writer who recomputes it — this
  is a documented limitation, not a surprise.

## Controls in `1.0.x`

- strict run-id regex and resolved-path checks;
- `fcntl.flock` around journal writes;
- state anchor (`last_event_hash`, `event_count`);
- semantic `PASS` check at append and verify time;
- gate decisions accepted only from the declared approver, on approve and on reject;
- task submits checked against the task owner, the task id and `allowed_files`;
- stage submits checked against the declared artifact owner;
- fail-closed SkillSpector gate and directory hash lock;
- `.gitignore` excludes `runs/`, `.env`, keys and quarantine;
- no secrets are read by the engine;
- real executors run in `bwrap` by default: the run directory is read-only,
  only declared artifact directories and `runtime/agent/` are writable, so
  `state.json`, the journal, the lock and evidence cannot be changed from
  inside a step; `FACTORY_*`/`PYTHONPATH` are removed from the child
  environment and runtime-owned files, including the journal append, are
  written with `O_NOFOLLOW`;
- per-OS sandbox guarantees: see `docs/sandbox-matrix.md` (Linux `bwrap` full;
  macOS/Windows degrade to `none` with a `RuntimeWarning` and only the
  `guard.py` tripwire remains).
- `factory setup-executor` does not grant `systemd1.manage-units`. The only
  passwordless root action is `pkexec` of `/usr/local/libexec/factory-root-helper`,
  which refuses arbitrary commands: its subcommand list is fixed, every path
  is checked, and it runs under a root-owned system interpreter, never under
  the operator's Python. `factory doctor` reports the old
  `50-factory-transient-units.rules` rule if it is still installed;
- with `--executor-user` the executor runs under a separate uid and gets no
  write access to the control plane. It keeps network access (the agent needs
  the model API) and can still read everything that is world-readable in the
  operator's home — see `docs/threat-model.md` §3.1;
- a human gate token is `exp.HMAC(key, run|subject|approver|action|exp)`,
  the key is at least 32 bytes, and the token expires within 24 hours;
- a checkpoint whose store belongs to another run is reported as `foreign`
  and fails verification, even when the signature itself is valid.

### What the role checks are not

`--role` and `--approver` are strings typed on the command line. Owner,
approver and `allowed_files` checks enforce the protocol and catch mistakes;
they are not authentication and not RBAC. A caller who can run `factory` can
type any role name. In the default runtime that caller is the sandboxed
executor and cannot write the control plane, but a local user outside the
sandbox still can: real authentication needs a trusted runner or a signed
checkpoint outside `runs/`.

## Residual risk

The hash chain is unkeyed. It detects accidental edits and naive tampering, not
a determined attacker with write access. An external HMAC checkpoint (`factory sign`)
is implemented in v1.0.0+; use it for a stronger threat model.
