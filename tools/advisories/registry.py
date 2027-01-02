"""Read from the public registries what a reviewer checks before trusting a young release."""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

from osv import OsvError, request_json

if TYPE_CHECKING:
    from lockfiles import Package
    from osv import Transport

NPM_URL = "https://registry.npmjs.org"
PYPI_URL = "https://pypi.org"
INSTALL_SCRIPTS = ("preinstall", "install", "postinstall")


class RegistryError(RuntimeError):
    """A release whose registry record could not be read."""


class NpmPerson(TypedDict, total=False):
    """An npm account.

    Attributes:
        name: The login.
    """

    name: str


class NpmTrustedPublisher(TypedDict, total=False):
    """The CI identity that published a version.

    Attributes:
        oidcConfigId: The publisher setting it matched.
    """

    oidcConfigId: str


class NpmPublisher(NpmPerson, total=False):
    """Who published a version.

    Attributes:
        approver: The person who approved a CI publish.
        trustedPublisher: The CI identity, for a CI publish.
    """

    approver: NpmPerson
    trustedPublisher: NpmTrustedPublisher


class NpmDist(TypedDict):
    """Where a version's archive is.

    Attributes:
        tarball: The archive's address.
        integrity: Its hash.
        attestations: Present when it has provenance.
    """

    tarball: str
    integrity: str
    attestations: NotRequired[dict[str, object]]


class NpmManifest(TypedDict):
    """One version in the npm registry.

    Attributes:
        dist: Its archive.
        scripts: Its scripts.
        gypfile: Whether installing it compiles native code.
        maintainers: The package's maintainers when it was published.
    """

    dist: NpmDist
    scripts: NotRequired[dict[str, str]]
    gypfile: NotRequired[bool]
    maintainers: NotRequired[list[NpmPerson]]
    _npmUser: NotRequired[NpmPublisher]


class NpmPackument(TypedDict):
    """A package in the npm registry.

    Attributes:
        time: Publication times by version.
        versions: The versions.
    """

    time: dict[str, str]
    versions: dict[str, NpmManifest]


class PypiDigests(TypedDict):
    """The hashes of one file.

    Attributes:
        sha256: The one uv locks.
    """

    sha256: str


class PypiFile(TypedDict):
    """One file of a PyPI release.

    Attributes:
        filename: The file name.
        packagetype: bdist_wheel or sdist.
        upload_time_iso_8601: When it was uploaded.
        yanked: Whether it was withdrawn.
        digests: Its hashes.
    """

    filename: str
    packagetype: str
    upload_time_iso_8601: str
    yanked: bool
    digests: PypiDigests


class PypiRelease(TypedDict):
    """One PyPI release.

    Attributes:
        urls: Its files.
    """

    urls: list[PypiFile]


class PypiPublisher(TypedDict, total=False):
    """The CI identity that published a file.

    Attributes:
        kind: The CI service.
        repository: The source repository.
    """

    kind: str
    repository: str


class PypiBundle(TypedDict):
    """One attestation bundle.

    Attributes:
        publisher: Who signed it.
    """

    publisher: PypiPublisher


class PypiProvenance(TypedDict):
    """The provenance of one file.

    Attributes:
        attestation_bundles: The bundles.
    """

    attestation_bundles: list[PypiBundle]


@dataclass(frozen=True)
class Release:
    """What the registry says about one published version.

    Attributes:
        uploaded: When its newest file was uploaded.
        runs_code: Whether installing it runs code from the package.
        publishers: Every identity that vouches for this publish.
        trusted: The identities a later version may be published by.
        provenance: Whether it carries provenance.
        withdrawn: Whether it was yanked.
        hashes: The hashes of its files, as a lockfile writes them.
    """

    uploaded: datetime
    runs_code: bool
    publishers: frozenset[str]
    trusted: frozenset[str]
    provenance: bool
    withdrawn: bool
    hashes: frozenset[str]


def read_release(package: Package, transport: Transport = request_json) -> Release:
    """Read one version's registry record.

    Args:
        package: The package version.
        transport: Sends the requests; tests replace it.

    Returns:
        The release.

    Raises:
        RegistryError: The record could not be read.
    """
    reader = _read_npm if package.ecosystem == "npm" else _read_pypi
    try:
        return reader(package, transport)
    except (OsvError, KeyError, TypeError, ValueError) as error:
        message = f"{package.name} {package.version} has no readable registry record: {error}"
        raise RegistryError(message) from error


def read_npm_manifest(package: Package, transport: Transport = request_json) -> dict[str, object]:
    """Read the manifest npm publishes for one version.

    Args:
        package: The package version.
        transport: Sends the request.

    Returns:
        The manifest.

    Raises:
        RegistryError: It could not be read.
    """
    name = urllib.parse.quote(package.name, safe="@")
    try:
        answer = transport(f"{NPM_URL}/{name}/{package.version}")
    except OsvError as error:
        raise RegistryError(str(error)) from error
    if not isinstance(answer, dict):
        message = f"{package.name} {package.version} has no readable manifest"
        raise RegistryError(message)
    return cast("dict[str, object]", answer)


def _read_npm(package: Package, transport: Transport) -> Release:
    """Read an npm version.

    Args:
        package: The package version.
        transport: Sends the request.

    Returns:
        The release.
    """
    name = urllib.parse.quote(package.name, safe="@")
    document = cast("NpmPackument", transport(f"{NPM_URL}/{name}"))
    manifest = document["versions"][package.version]
    user = manifest.get("_npmUser", {})
    config = user.get("trustedPublisher", {}).get("oidcConfigId")
    people = {user.get("approver", {}).get("name") if config else user.get("name")}
    publishers = {f"npm:{person}" for person in people if person}
    if config:
        publishers.add(f"ci:{config.removeprefix('oidc:')}")
    maintainers = {
        f"npm:{person['name']}" for person in manifest.get("maintainers", []) if "name" in person
    }
    scripts = manifest.get("scripts", {})
    return Release(
        uploaded=datetime.fromisoformat(document["time"][package.version]),
        runs_code=manifest.get("gypfile", False)
        or any(script in scripts for script in INSTALL_SCRIPTS),
        publishers=frozenset(publishers),
        trusted=frozenset(publishers | maintainers),
        provenance="attestations" in manifest["dist"],
        withdrawn=False,
        hashes=frozenset({manifest["dist"]["integrity"]}),
    )


def _read_pypi(package: Package, transport: Transport) -> Release:
    """Read a PyPI release.

    PyPI does not publish who uploaded a release, so the identity comes from its provenance.

    Args:
        package: The package version.
        transport: Sends the requests.

    Returns:
        The release.
    """
    base = f"{package.name}/{package.version}"
    files = cast("PypiRelease", transport(f"{PYPI_URL}/pypi/{base}/json"))["urls"]
    wheels = [item for item in files if item["packagetype"] == "bdist_wheel"]
    publishers = _read_pypi_publishers(base, (wheels or files)[0]["filename"], transport)
    return Release(
        uploaded=max(datetime.fromisoformat(item["upload_time_iso_8601"]) for item in files),
        runs_code=not wheels,
        publishers=publishers,
        trusted=publishers,
        provenance=bool(publishers),
        withdrawn=any(item["yanked"] for item in files),
        hashes=frozenset(f"sha256:{item['digests']['sha256']}" for item in files),
    )


def _read_pypi_publishers(base: str, filename: str, transport: Transport) -> frozenset[str]:
    """Read who signed one PyPI file.

    Args:
        base: The name/version.
        filename: The file.
        transport: Sends the request.

    Returns:
        The signing repositories, or nothing when the file has no provenance.

    Raises:
        OsvError: The lookup failed for another reason than missing provenance.
    """
    try:
        answer = transport(f"{PYPI_URL}/integrity/{base}/{filename}/provenance")
    except OsvError as error:
        if str(error).endswith("HTTP 404"):
            return frozenset()
        raise
    bundles = cast("PypiProvenance", answer)["attestation_bundles"]
    return frozenset(
        f"{bundle['publisher'].get('kind')}:{bundle['publisher'].get('repository')}"
        for bundle in bundles
    )
