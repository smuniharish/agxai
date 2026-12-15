# Security Policy

## Supported versions

| Version | Supported |
| --- | --- |
| 2.x | Yes: security fixes are released as 2.x patch versions |
| 1.x | No: upgrade to 2.x |
| 0.1.x | No: upgrade to 2.x |

Fixes are made on the latest 2.x release. Unreleased development code receives
fixes before release.

## Reporting a vulnerability

Please report suspected vulnerabilities privately to
samamuniharish@gmail.com. Include a clear description, affected versions,
reproduction steps, potential impact, and any suggested mitigation. Do not
include credentials or sensitive production data.

We will acknowledge a report, assess impact, and coordinate disclosure with the
reporter when possible. Please do not publish details until a fix or mitigation
is available.

## Explainability data guidance

Explainability artifacts can contain sensitive application context. Deployers
are responsible for:

- selecting conservative capture settings;
- applying disclosure policy at capture, storage, export, and display;
- configuring retention, access control, and encryption for chosen storage and
  external services, and erasing runs with `ProvenanceStore.delete_run`;
- keeping API keys and connection strings outside source control; and
- reviewing integrations' own security and data-handling terms.

Built-in explanations do not request or infer private model chain-of-thought.
Keep private reasoning out of captured state and evidence; the redactor cannot
reliably identify it in arbitrary text.
Do not rely on explanation artifacts as a substitute for authorization,
auditing, incident response, or security controls.

## Security changes

Contributors should document security-relevant capture, retention, export, and
failure-mode changes, and add focused tests where practical.
