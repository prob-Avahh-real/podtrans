"""CLI still exposes pipe/serve and adds coordinator/worker."""
from podtrans.cli import _build_parser


def test_cli_keeps_pipe_and_serve_and_adds_cluster_commands():
    parser = _build_parser()
    pipe = parser.parse_args(["pipe", "in.mp3", "--langs", "en"])
    assert pipe.command == "pipe"
    serve = parser.parse_args(["serve", "--port", "8100"])
    assert serve.command == "serve"
    coord = parser.parse_args(["coordinator", "--port", "8100"])
    assert coord.command == "coordinator"
    worker = parser.parse_args(["worker", "--cluster-dir", ".podtrans-cluster"])
    assert worker.command == "worker"
