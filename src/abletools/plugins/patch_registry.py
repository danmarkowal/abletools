import importlib
import importlib.util
import inspect
import pkgutil
import sys


from pathlib import Path
from typing import Any, Dict, List, Optional


from abletools.api.patch import PluginPatch
import abletools.plugins.patches as default_patches_package


class PatchError(Exception):
    pass


class PatchRegistry:
    def __init__(self, patches: Optional[List[PluginPatch]] = None) -> None:
        self._patches: List[PluginPatch] = list(patches or [])

    def load_default_patches(self) -> None:
        """Loads the patches that come with abletools, i.e. every patch in the abletools.plugins.patches package
        (including the ones the harness made)."""
        for module_info in sorted(pkgutil.iter_modules(default_patches_package.__path__), key=lambda info: info.name):
            module = importlib.import_module(
                f"{default_patches_package.__name__}.{module_info.name}")
            self._patches.extend(_find_patches(module))

    def load_user_patches(self, dir_path: Path) -> None:
        """Dynamically loads .py files from a user-specified directory.

        :param dir_path: The path to the directory containing the patches to load.
        """

        app_root = str(Path(__file__).parent.absolute())
        if app_root not in sys.path:
            sys.path.append(app_root)

        for file_path in dir_path.glob("*.py"):
            module_name = file_path.stem

            try:
                # Load the file as a module dynamically
                spec = importlib.util.spec_from_file_location(
                    module_name, file_path)
                if spec and spec.loader:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)

                    self._patches.extend(_find_patches(module))
            except Exception as e:
                raise PatchError(
                    f"Failed to load patch file {file_path.name}. Error: {e}")

    def apply_user_patch(self, plugin_data: str, metadata: Dict[str, Any]) -> str:
        """Applies the user patch that matches the given plugin metadata to the plugin data."""
        patch = self.find_patch(metadata)
        if patch is None:
            return plugin_data
        return patch.apply(plugin_data, metadata)

    def apply_controller_patch(self, plugin_data: str, metadata: Dict[str, Any]) -> Optional[str]:
        """Makes the VST3 controller state with the patch that matches the plugin, or returns None to leave it empty."""
        patch = self.find_patch(metadata)
        if patch is None:
            return None
        return patch.apply_controller(plugin_data, metadata)

    def find_patch(self, metadata: Dict[str, Any]) -> Optional[PluginPatch]:
        """Returns the patch that applies to a plugin, or None if none does."""
        applicable_patches: List[PluginPatch] = [
            patch for patch in self._patches if patch.should_apply(metadata)]
        if len(applicable_patches) == 0:
            return None
        if len(applicable_patches) > 1:
            names = ", ".join(f"'{patch.name}'" for patch in applicable_patches)
            raise PatchError(
                f"Multiple patches ({names}) apply to plugin with metadata {metadata}")
        return applicable_patches[0]

    def get_patches(self) -> List[PluginPatch]:
        """Returns the patches currently registered in the registry."""
        return list(self._patches)

    def get_patch_count(self) -> int:
        """Returns the number of patches currently registered in the registry."""
        return len(self._patches)


def _find_patches(module: Any) -> List[PluginPatch]:
    """Returns an instance of each patch class defined in a module (not the ones it imports)."""
    return [obj() for _, obj in inspect.getmembers(module, inspect.isclass)
            if issubclass(obj, PluginPatch) and obj is not PluginPatch and not inspect.isabstract(obj)
            and obj.__module__ == module.__name__]
