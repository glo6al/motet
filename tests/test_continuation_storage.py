#!/usr/bin/env python3
"""Compatibility entry point for the extracted continuation storage tests."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import continuation_storage
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'duplum' / 'tests'))
from test_duplum_continuation_storage import StoragePolicyTests

if __name__ == '__main__':
    unittest.main()
