"""Signal handling for standalone, single-threaded simulation nodes."""

from contextlib import ExitStack
import os
import signal


def run_node(factory):
    """Finish the current callback, then stop with publishers and stores still valid.

    Only this main thread owns the ROS context. Neither a signal handler nor a
    background thread may interrupt a journal operation or shut down DDS first.
    """
    import rclpy
    from rclpy.signals import SignalHandlerOptions

    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    with ExitStack() as cleanup:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, request_stop)
            cleanup.callback(signal.signal, sig, previous)
        rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
        cleanup.callback(rclpy.try_shutdown, uninstall_handlers=False)
        node = factory()
        # Keep the domain role until the node and its publishers are gone.
        owner = getattr(node, 'owner', None)
        if owner is not None:
            cleanup.callback(owner.close)
        cleanup.callback(node.destroy_node)
        cleanup.callback(node.stop)
        executor = rclpy.get_global_executor()
        if not executor.add_node(node):
            raise RuntimeError('Simulation node already belongs to an executor')
        cleanup.callback(executor.remove_node, node)
        # The G4 launcher gives the application nodes a chance to stop before
        # signalling the bridge and Gazebo. Other launchers use signals only.
        stop_file = os.environ.get('G4_SIM_STOP_FILE')
        while not stopping and executor.context.ok():
            if stop_file and os.path.isfile(stop_file):
                break
            executor.spin_once(timeout_sec=0.05)
    print(f'Stopped simulation node {factory.__name__}', flush=True)
