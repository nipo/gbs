"""YAML loaders for GBS configuration files

Loads partition, library, repository, and project definitions from YAML files.
Supports pluggable repository loaders for custom formats.
"""

import re
import yaml
from pathlib import Path
from typing import Any, Callable, Type

from .model import Repository
from ..logging import get_logger
from ..utils import expand_path


logger = get_logger(__name__)


class LoadError(Exception):
    """Error loading configuration file"""
    pass


class RepositoryLoader:
    """Base class for repository loader plugins

    Repository loaders are instantiated with a path and provide a load()
    method to load the repository from that path.
    """

    def __init__(self, path: Path):
        """Initialize repository loader

        Args:
            path: Path to the repository root or definition file
        """
        self.path = path

    def load(self) -> Repository:
        """Load a repository from the configured path

        Returns:
            Repository object

        Raises:
            LoadError: If repository cannot be loaded
        """
        raise NotImplementedError("Subclasses must implement load()")


# Registry of repository loaders
_REPOSITORY_LOADERS: dict[str, Type[RepositoryLoader]] = {}
_loaders_discovered: bool = False


def register_repository_loader(name: str, loader_class: Type[RepositoryLoader]):
    """Register a custom repository loader class

    Args:
        name: Fully qualified name for the loader (e.g., "nsl-tree")
        loader_class: RepositoryLoader class (not instance)
    """
    _REPOSITORY_LOADERS[name] = loader_class
    logger.debug(f"Registered repository loader: {name}")


def discover_repository_loaders():
    """Discover all repository loaders via the unified plugin system

    Iterates over all registered plugins and calls their
    enumerate_repository_parsers() methods to discover parsers.
    Each parser class is registered using register_repository_loader().
    """
    global _loaders_discovered

    if _loaders_discovered:
        return

    logger.info("Discovering repository loaders via plugin system...")

    # Import here to avoid circular dependency
    from ..plugins.loader import get_plugin_registry

    # Get the plugin registry (which auto-discovers plugins)
    plugin_registry = get_plugin_registry()

    # Iterate over each plugin and get its repository parser classes
    for plugin in plugin_registry.get_all_plugins():
        # Get repository parser classes provided by this plugin (dict of name -> class)
        parser_classes = plugin.enumerate_repository_parsers()

        # Register each parser class
        for name, loader_class in parser_classes.items():
            # Validate that it's a RepositoryLoader subclass
            if not isinstance(loader_class, type) or not issubclass(loader_class, RepositoryLoader):
                logger.warning(
                    f"Repository parser '{name}' from plugin {plugin.name} "
                    f"is not a RepositoryLoader subclass"
                )
                continue

            # Register the parser class
            register_repository_loader(name, loader_class)
            logger.debug(f"Registered repository parser: {name} from {plugin.name}")

    _loaders_discovered = True
    logger.info(f"Repository loader discovery complete: {len(_REPOSITORY_LOADERS)} loaders")


def get_repository_loader(name: str) -> Type[RepositoryLoader]:
    """Get a repository loader class by name

    On first call, discovers all repository loaders from the plugin system.

    Args:
        name: Loader name (e.g., "nsl-tree")

    Returns:
        RepositoryLoader class (not instance)

    Raises:
        LoadError: If loader is not registered
    """
    # Discover loaders from plugins on first use
    discover_repository_loaders()

    # Check if registered
    if name in _REPOSITORY_LOADERS:
        return _REPOSITORY_LOADERS[name]

    raise LoadError(
        f"Repository loader '{name}' not registered. "
        f"Available loaders: {', '.join(_REPOSITORY_LOADERS.keys()) if _REPOSITORY_LOADERS else 'none'}"
    )


def load_repository(path: Path) -> Repository:
    """Load a repository using the plugin system

    Delegates to the YAML repository loader plugin.

    Args:
        path: Path to repository file

    Returns:
        Repository object

    Raises:
        LoadError: If file cannot be loaded or is invalid
    """
    # Use YAML loader from plugin
    loader_class = get_repository_loader("yaml")
    loader = loader_class(path)
    return loader.load()


def load_project(path: Path):
    """Load a project definition from a YAML file

    Args:
        path: Path to project YAML file

    Returns:
        Project object

    Raises:
        LoadError: If file cannot be loaded or is invalid
    """
    # Import here to avoid circular dependency
    from ..project.dfx import (DfxConfig, DfxError, DfxModule, PLATFORM_TYPE,
                               module_platform_resolve)
    from ..project.model import ProjectModel as Project, OutputGroup, OutputFile

    logger.debug(f"Loading project from {path}")

    # Load YAML file
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
            if data is None:
                raise LoadError(f"Empty or invalid YAML file: {path}")
    except FileNotFoundError:
        raise LoadError(f"File not found: {path}")
    except yaml.YAMLError as e:
        raise LoadError(f"YAML parse error in {path}: {e}")
    except Exception as e:
        raise LoadError(f"Error loading {path}: {e}")

    # Required fields
    required_fields = ["name", "root", "output"]
    for field in required_fields:
        if field not in data:
            raise LoadError(f"Project file {path} missing required field '{field}'")

    name = data["name"]
    description = data.get("description")

    # Parse max_parallel setting
    max_parallel = data.get("max_parallel")
    if max_parallel is not None:
        try:
            max_parallel = int(max_parallel)
            if max_parallel < 1:
                logger.warning(f"max_parallel must be >= 1 in {path}, ignoring")
                max_parallel = None
        except (ValueError, TypeError):
            logger.warning(f"Invalid max_parallel value in {path}, ignoring")
            max_parallel = None

    # Load root partition(s) (inline definition)
    # Supports single dict (backward compatible) or list of named partitions
    root_data = data["root"]
    base_path = path.parent

    from ..project.partition import parse_partition_template
    root_partition_templates = {}
    # Root partition name to its `dfx:` section
    root_dfx = {}

    def root_dfx_parse(name: str, entry: dict) -> None:
        if "dfx" in entry:
            try:
                root_dfx[name] = DfxConfig.parse(entry["dfx"], base_path)
            except DfxError as e:
                raise LoadError(f"Root partition '{name}': 'dfx': {e}")
        elif PLATFORM_TYPE in root_partition_templates[name].get_all_file_types():
            # The sources of a module: its partition comes from the platform
            root_dfx[name] = DfxModule(None)

    if isinstance(root_data, list):
        # Multiple named partitions
        for entry in root_data:
            if not isinstance(entry, dict) or "name" not in entry:
                raise LoadError("Each root partition must be a dict with a 'name' field")
            name = entry["name"]
            if name in root_partition_templates:
                raise LoadError(f"Duplicate root partition name: '{name}'")
            root_partition_templates[name] = parse_partition_template(entry, base_path, default_name=name)
            root_dfx_parse(name, entry)
    elif isinstance(root_data, dict):
        # Single partition (backward compatible)
        template = parse_partition_template(root_data, base_path)
        root_partition_templates[template.name] = template
        root_dfx_parse(template.name, root_data)
    else:
        raise LoadError("'root' must be a dict or a list of dicts")

    # Parse output groups
    output_data = data.get("output", [])
    if not isinstance(output_data, list):
        raise LoadError("'output' must be a list of output groups")
    if not output_data:
        raise LoadError("Project must define at least one output group")

    output_groups = []
    for og_data in output_data:
        if not isinstance(og_data, dict):
            raise LoadError("Each output group must be a dictionary")

        # Required fields
        if "name" not in og_data:
            raise LoadError("Output group missing required field 'name'")
        og_name = og_data["name"]

        # DFX is declared by the root partition of the group
        og_partition = og_data.get("partition")
        og_root = og_partition
        if og_root is None and len(root_partition_templates) == 1:
            og_root = next(iter(root_partition_templates))
        if "dfx" in og_data:
            raise LoadError(f"Output group '{og_name}': 'dfx' goes in the root partition "
                            f"{repr(og_root) + ' ' if og_root else ''}the group builds")
        og_dfx = root_dfx.get(og_root)

        # A module group takes its top from its platform
        if "topcell" not in og_data and not isinstance(og_dfx, DfxModule):
            raise LoadError(f"Output group '{og_name}' missing required field 'topcell'")
        og_topcell = og_data.get("topcell", "")
        og_filter_vars = og_data.get("filter_vars", {})
        og_backend_config = og_data.get("backend_config", {})
        og_target = og_data.get("target", {})

        # Validate target if present
        if og_target:
            if not isinstance(og_target, dict):
                raise LoadError(f"Output group '{og_name}': 'target' must be a dictionary")
            if "part" not in og_target:
                raise LoadError(f"Output group '{og_name}': 'target' must specify 'part' (device part number)")

        og_simulation = og_data.get("simulation", {})
        if not isinstance(og_simulation, dict):
            raise LoadError(f"Output group '{og_name}': 'simulation' must be a dictionary")
        unknown = set(og_simulation) - {"success_regex", "max_simulation_time"}
        if unknown:
            raise LoadError(f"Output group '{og_name}': unknown 'simulation' keys: "
                            f"{', '.join(sorted(unknown))}")
        for key, value in og_simulation.items():
            if not isinstance(value, str):
                raise LoadError(f"Output group '{og_name}': 'simulation.{key}' must be a string")
        if "success_regex" in og_simulation:
            try:
                re.compile(og_simulation["success_regex"])
            except re.error as e:
                raise LoadError(f"Output group '{og_name}': 'simulation.success_regex' "
                                f"is not a valid regular expression: {e}")

        # Parse output files
        og_outputs = []
        outputs_data = og_data.get("outputs", [])
        for output_spec in outputs_data:
            if not isinstance(output_spec, dict):
                raise LoadError(f"Output in group '{og_name}' must be a dictionary")
            if "type" not in output_spec:
                raise LoadError(f"Output in group '{og_name}' missing 'type'")
            if "path" not in output_spec:
                raise LoadError(f"Output in group '{og_name}' missing 'path'")

            # Resolve relative output paths against the project directory, the
            # same way source files are resolved. Without this they would be
            # resolved against the current working directory, which is wrong
            # when the project is built from a suite (cwd is the suite dir).
            output_path = Path(output_spec["path"])
            if not output_path.is_absolute():
                output_path = base_path / output_path

            output_partition = output_spec.get("dfx_partition")
            if og_dfx is not None:
                try:
                    og_dfx.output_check(output_spec["type"], output_partition)
                except DfxError as e:
                    raise LoadError(f"Output group '{og_name}': {e}")
            elif output_partition is not None:
                raise LoadError(f"Output in group '{og_name}': 'dfx_partition' needs a "
                                f"'dfx' section in the root partition of the group")

            output_file = OutputFile(
                type=output_spec["type"],
                path=output_path,
                dfx_partition=output_partition
            )
            og_outputs.append(output_file)

        # Parse constraints; a lone name may be given instead of a
        # one-element list
        def constraint_list(key: str) -> list[str]:
            value = og_data.get(key, [])
            if isinstance(value, str):
                return [value]
            if not isinstance(value, list):
                raise LoadError(f"Output group '{og_name}': '{key}' must be a list of names")
            return value

        og_require_passes = constraint_list("require_passes")
        og_exclude_passes = constraint_list("exclude_passes")
        og_require_backends = constraint_list("require_backends")
        og_exclude_backends = constraint_list("exclude_backends")
        og_exclude_dispatchers = constraint_list("exclude_dispatchers")

        output_group = OutputGroup(
            name=og_name,
            topcell=og_topcell,
            filter_vars=og_filter_vars,
            backend_config=og_backend_config,
            outputs=og_outputs,
            target=og_target,
            simulation=og_simulation,
            partition=og_partition,
            dfx=og_dfx,
            require_passes=og_require_passes,
            exclude_passes=og_exclude_passes,
            require_backends=og_require_backends,
            exclude_backends=og_exclude_backends,
            exclude_dispatchers=og_exclude_dispatchers
        )
        output_groups.append(output_group)

    # Module groups take their part and partition from their platform
    producers = {o.path.resolve(): (og.target, og.dfx)
                 for og in output_groups for o in og.outputs if o.type == PLATFORM_TYPE}
    for og in output_groups:
        if not isinstance(og.dfx, DfxModule):
            continue
        template = root_partition_templates[og.partition or next(iter(root_partition_templates))]
        packages = [s.path for s in template.get_all_sources_of_type(PLATFORM_TYPE)]
        try:
            og.dfx, og.target, entity = module_platform_resolve(og.dfx, og.target, packages,
                                                                producers)
        except DfxError as e:
            raise LoadError(f"Output group '{og.name}' builds a DFX module: {e}")
        if not og.topcell:
            og.topcell = entity

    project = Project(
        name=name,
        root_partition_templates=root_partition_templates,
        output_groups=output_groups,
        description=description,
        raw_config=data,
        max_parallel=max_parallel
    )

    logger.info(f"Loaded project '{name}' with {len(output_groups)} output groups")
    return project


def _load_single_repository(repo_spec: dict[str, Any], project_base_path: Path) -> Repository | None:
    """Load a single repository from a specification

    Args:
        repo_spec: Repository specification dict
        project_base_path: Base path for resolving relative paths

    Returns:
        Repository object, or None if loading failed

    Raises:
        LoadError: If repository specification is invalid
    """
    if not isinstance(repo_spec, dict):
        raise LoadError(f"Repository specification must be a dict, got {type(repo_spec)}")

    if "path" not in repo_spec:
        raise LoadError("Repository specification must include 'path'")

    # Expand ~ and environment variables in path
    repo_path = expand_path(repo_spec["path"])

    # Resolve relative paths
    if not repo_path.is_absolute():
        repo_path = project_base_path / repo_path

    # Get loader (default to YAML loader)
    loader_name = repo_spec.get("loader", None)

    if loader_name:
        # Use custom loader - get the class and instantiate it with path
        loader_class = get_repository_loader(loader_name)
        logger.info(f"Loading repository from {repo_path} using {loader_name}")
        loader_instance = loader_class(repo_path)
        repository = loader_instance.load()
    else:
        # Use default YAML loader
        logger.info(f"Loading repository from {repo_path} using default YAML loader")
        repository = load_repository(repo_path)

    if "name" in repo_spec:
        repository.name = repo_spec["name"]

    return repository


def load_repositories_from_project(project_data: dict[str, Any], project_base_path: Path, gbs_config=None) -> list[Repository]:
    """Load repositories specified in a project file

    Merges repositories from multiple sources:
    1. Config-level repositories (from GBSConfig)
    2. Project-level repositories (from project file)

    Args:
        project_data: Parsed project YAML data
        project_base_path: Base path for resolving relative repository paths
        gbs_config: Optional GBSConfig for merging config repositories

    Returns:
        List of loaded Repository objects

    Raises:
        LoadError: If any repository cannot be loaded
    """
    repositories = []

    # 1. Load config-level repositories first
    if gbs_config is not None and gbs_config.repositories:
        logger.debug(f"Loading {len(gbs_config.repositories)} config-level repositories")
        for repo_spec in gbs_config.repositories:
            repo = _load_single_repository(repo_spec, project_base_path)
            if repo:
                repositories.append(repo)

    # 2. Load project-level repositories
    if "repositories" in project_data:
        logger.debug(f"Loading project-level repositories")
        for repo_spec in project_data["repositories"]:
            repo = _load_single_repository(repo_spec, project_base_path)
            if repo:
                repositories.append(repo)

    logger.info(f"Loaded {len(repositories)} repositories total (config + project)")
    return repositories


def load_project_with_repositories(path: Path) -> tuple[Any, list[Repository]]:
    """Load a project and its specified repositories

    Convenience function that loads a project and any repositories specified
    in the project file and config.

    Args:
        path: Path to project YAML file

    Returns:
        Tuple of (Project, list of Repository)

    Raises:
        LoadError: If project or repositories cannot be loaded
    """
    # Load project
    project = load_project(path)

    # Use the project's raw_config instead of reloading the YAML file
    repositories = load_repositories_from_project(project.raw_config, path.parent, gbs_config=None)

    return project, repositories
