def pytest_configure(config):
    # Registered here so it works under both the root and the package pytest configuration.
    config.addinivalue_line("markers", "ocr: runs the real Tesseract binary")
