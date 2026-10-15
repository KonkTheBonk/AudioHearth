# Privacy and user freedom

These are development principles for Audiobook Studio, recorded on 11 October
2026. They explain the maintainer's intentions. They are not additional licence
conditions, a privacy audit, a warranty, or a requirement imposed on downstream
forks. The software licence is described in [the project licence](../LICENSING.md).

## Users control their computers

Support users running, inspecting and modifying the software on hardware they
control. Keep the application understandable and avoid unnecessary dependence
on the maintainer or a central service. Do not add restrictions on commercial
use to the original-code licence. Preserve the sharing obligations of the AGPL
and the terms applicable to third-party components.

## Privacy should be the default

Prefer local processing and local storage of books, voice recordings, generated
audio and settings. Do not design routine use around uploading that material to
the maintainer, monitoring users, or identifying them.

Explain network activity and any user-selected remote processing clearly. A
model download, update check, website crawl or remote backend is not the same
as an entirely offline workflow. Review actual data flows before making claims
about the privacy behaviour of a particular release.

Keep planned rights acknowledgements and model-licence acceptance records local.
Any AI-origin marking should avoid user identities, device identifiers, private
paths and tracking payloads, and should be applied locally where feasible.

## Give users information and meaningful choices

Keep the crawler and model choice, including Breeze, available within the agreed
release plan. Clearly explain model restrictions, external-service terms and
relevant responsibilities before a choice has consequences. Distinguish notices
and product defaults from the freedoms granted by the software licence.

Do not treat an acknowledgement as proof that a person has rights, or as a
promise that the maintainer can control modified copies on someone else's machine.
Assess any required safeguard against applicable obligations and these principles;
do not promise that every optional control or unmarked-output mode is legally adequate.

## Respect other people's rights

Use examples we have the right to share, credit other developers and preserve
their licence terms. Explain that access to a book or possession of a recording
does not necessarily grant every right needed to publish narration or reproduce
a person's voice. Do not promote infringement or impersonation.

The project does not claim rights over user content through its software licence.
It also cannot grant rights belonging to authors, speakers or other third parties.

## Be honest about what is implemented

Keep the private release plan and public documentation aligned with verified
behaviour. Identify pending safeguards and unresolved third-party terms. Do not
describe intended privacy features as already implemented or certify a release
merely because its licence paperwork exists.
