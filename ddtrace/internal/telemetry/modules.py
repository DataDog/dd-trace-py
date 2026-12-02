import sys


def get_newly_imported_modules(already_imported: set[str]) -> set[str]:
    if len(already_imported) >= len(sys.modules) and already_imported.issuperset(sys.modules):
        return set()
    new_modules = sys.modules.keys() - already_imported
    already_imported.update(new_modules)
    return new_modules
