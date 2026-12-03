"""Register the Factory page using Omnigent's V1 extension manifest."""
from omnigent.extensions import (
    EXTENSION_API_VERSION,
    ExtensionEntrypoints,
    ExtensionManifest,
    ExtensionPermission,
    PageContribution,
    PrimaryNavigationContribution,
)


def get_manifest() -> ExtensionManifest:
    return ExtensionManifest(
        id="jomak.factory",
        display_name="Factory",
        distribution="omnigent-factory-extension",
        version="0.1.0",
        requires_omnigent=">=0.24.0.dev0,<1",
        extension_api=EXTENSION_API_VERSION,
        entrypoints=ExtensionEntrypoints(
            browser="dist/extension.js",
            browser_css="dist/extension.css",
        ),
        permissions=frozenset({
            ExtensionPermission.NAVIGATION,
            ExtensionPermission.SESSIONS_READ,
        }),
        pages=(
            PageContribution(
                id="jomak.factory.home", title="Factory", route="home", view="home"
            ),
        ),
        primary_navigation=(
            PrimaryNavigationContribution(
                id="jomak.factory.primary-nav",
                label="Factory",
                page="jomak.factory.home",
                icon="puzzle",
            ),
        ),
    )
