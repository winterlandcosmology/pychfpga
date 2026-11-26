"""raw_acq --log-file also writes every log, warning and thread traceback to a file (ported from
vb/hirax/ct 8fe979e6).

The server logged only to stderr, so a receive-thread traceback was visible only in the
terminal that started it. Run in a subprocess: the setup reconfigures logging (wtl dictConfig)
and replaces the process-wide exception hooks.
"""
import subprocess
import sys
import textwrap


def test_log_file_gets_logs_warnings_and_thread_tracebacks(tmp_path):
    log_file = tmp_path / "raw_acq_server.log"
    script = textwrap.dedent(f"""
        import logging, threading, warnings
        from pychfpga.raw_acq.__main__ import setup_logging
        setup_logging('INFO', {str(log_file)!r})
        logging.getLogger('pychfpga.raw_acq.receiver').info('receiver started')
        logging.getLogger('pychfpga.raw_acq.receiver').debug('below the level')
        warnings.warn('a captured warning')
        def fail():
            raise RuntimeError('receive thread died')
        t = threading.Thread(target=fail, name='rx-thread')
        t.start(); t.join()
    """)
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, timeout=60)

    text = log_file.read_text()
    assert "receiver started" in text
    assert "below the level" not in text
    assert "a captured warning" in text
    assert "Uncaught exception in thread rx-thread" in text
    assert "RuntimeError: receive thread died" in text
