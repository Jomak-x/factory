"""Register the Factory board in the Omnigent navigation."""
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
        id="jomak.factory-board",
        display_name="Factory board",
        distribution="omnigent-factory-board",
        version="0.1.0",
        requires_omnigent=">=0.24.0.dev0,<1",
        extension_api=EXTENSION_API_VERSION,
        entrypoints=ExtensionEntrypoints(browser="dist/extension.js"),
        permissions=frozenset({
            ExtensionPermission.NAVIGATION,
            ExtensionPermission.FACTORY_BOARD,
        }),
        pages=(
            PageContribution(
                id="jomak.factory-board.home", title="Factory board", route="home", view="home"
            ),
            PageContribution(
                id="jomak.factory-board.policies", title="Policies", route="policies", view="policies"
            ),
            PageContribution(
                id="jomak.factory-board.cockpit", title="Cockpit", route="cockpit", view="cockpit"
            ),
        ),
        primary_navigation=(
            PrimaryNavigationContribution(
                id="jomak.factory-board.primary-nav",
                label="Factory board",
                page="jomak.factory-board.home",
                icon="puzzle",
            ),
            PrimaryNavigationContribution(
                id="jomak.factory-board.cockpit-nav",
                label="Cockpit",
                page="jomak.factory-board.cockpit",
                icon="dashboard",
            ),
        ),
    )
