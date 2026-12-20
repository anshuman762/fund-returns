def pytest_configure(config):
    config.addinivalue_line("markers", "slow: slow tests, skipped unless FR_RUN_SLOW=1")
