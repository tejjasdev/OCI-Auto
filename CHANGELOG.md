# Changelog

## 0.3.0
* `keygen`: SSH key pair generated locally before launch, private key kept 0600 and never printed; `plan` blocks if it is missing; fingerprint + backup reminder.
* Public-key structure validation at `plan` time (truncated/mangled keys no longer fail at the moment capacity appears).
* Instance principals: tenancy read from the instance (config value optional).
* `assert_exact_request`: the launch request is compared with the approved configuration (10 fields) right before sending.
* `AGENT_SETUP.md` for running the daemon through an AI agent; IAM guide: verified permissions + instance-principal procedure (one-hour propagation).
* PR-review fixes: `plan` re-reads the SSH key state every time (a repaired key was hidden for up to 10 min by the discovery reuse); every key in a multi-key `.pub` file is validated; docs put `keygen` in the reading path; AGENT_SETUP pins/shows the commit.
* systemd unit: removed `MemoryDenyWriteExecute` (cannot be tested here, can break cffi/OpenSSL Python).

## 0.2.1 / 0.2.0 / 0.1.0
See `REVIEW.md`.
