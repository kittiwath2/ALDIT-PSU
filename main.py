"""Primary launcher for the live cooperative-audit desktop application."""
from coop_auditor import launch_connection_window


if __name__ == "__main__":
    launch_connection_window("server_profiles.json")
