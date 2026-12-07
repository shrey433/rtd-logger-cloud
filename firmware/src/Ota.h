#pragma once

// Over-the-air updates. The logger asks <otaUrl>/<device>/manifest.json for a release, installs it into the
// spare firmware slot if it is newer and signed with our key, and restarts. A new version is on trial: it is
// kept only once a reading has been accepted by the cloud; otherwise the bootloader goes back to the old one.
namespace Ota {
// Call once in setup(), after Identity::load().
void begin();

// Call from loop(): schedules update checks and ends a trial that has run out of time.
void poll();

// Call whenever the cloud acknowledged a reading: this firmware demonstrably works.
void confirm();
}  // namespace Ota
