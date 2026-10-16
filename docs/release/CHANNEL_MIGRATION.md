# Legacy updater channel migration

Current apps check `docker.io/konkthebonk/audiohearth:channel`. Apps through
0.3.11 still check `docker.io/konkthebonk/audiobook-studio:channel`: their code
cannot learn a new repository until it receives the new AppImage.

The compatibility channel is a migration entry point for those old binaries.
It does not move current images or updaters back to the old project name.

## Review before publication

`servers/tools/images.py bridge-channel` copies the **already published live
channel image** from the new repository to the old channel tag. It does not
construct a release from local files, run a container, rebuild an image, or
modify release records. It pins the pulled image ID before pushing, so a
subsequent tag movement cannot change the source of that push.

First inspect the operation without engine or registry access:

```sh
python servers/tools/images.py bridge-channel --dry-run
```

After independent review/merge and explicit authorization to publish the
compatibility tag, the maintainer can run:

```sh
python servers/tools/images.py bridge-channel
```

This writes `konkthebonk/audiobook-studio:channel` and requires push access to
that repository. It leaves `konkthebonk/audiohearth:channel` unchanged. The
legacy channel must be readable by the older installations it is meant to
migrate; a public compatibility tag/repository also lets expired logins recover.

## Verify the published migration

Record the returned legacy manifest digest, read its `/release/images.json`
without starting a container, and compare it with the canonical channel's
payload. Check that release/app versions, image refs, and the AppImage's
reference, filename, SHA-256 and size agree. Then verify that the actual 0.3.11
updater can fetch that channel and discover the new AppImage before claiming
installed users migrate automatically. A current-source fixture cannot prove
registry publication or old packaged-app acceptance.

Retain the compatibility entry point while old installations need it. Future
updates use the new channel once the AppImage has been replaced. Do not delete
old service-image digests solely because the bridge exists: an old installation
can still reference them before completing migration.

The implementation PR prepares this operation; merging it does not publish the
bridge or certify the migration. Keep that operational step explicit.
