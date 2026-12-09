#!/usr/bin/env python3
"""Entry point: python3 create_character.py [create|resume|status|set-active|delete|rollback|doctor]"""

import sys

from character_factory.cli import main

if __name__ == "__main__":
    sys.exit(main())
