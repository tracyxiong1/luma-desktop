"""Load the supervised Shell from its own checked-hash module cache."""
if __name__ == "__main__":
    from time import monotonic_ns, process_time_ns, thread_time_ns

    entry_ns = monotonic_ns()
    entry_cpu_ns = process_time_ns(), thread_time_ns()
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    import sys

    # Pin the sibling source even if another module named main is available.
    spec = spec_from_file_location("luma_shell_main", Path(__file__).with_name("main.py"))
    shell = module_from_spec(spec)
    sys.modules[spec.name] = shell
    spec.loader.exec_module(shell)
    sys.exit(shell.main(entry_ns, entry_cpu_ns))
