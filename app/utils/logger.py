"""
Logger Configuration
Configures application-wide logging
"""

import logging
import sys
from app.config import settings


def _resolve_level(name):
    """Map a LOG_LEVEL name to a logging level, or None if it is invalid."""
    level = getattr(logging, str(name).strip().upper(), None)
    return level if isinstance(level, int) and not isinstance(level, bool) else None


def setup_logging():
    """Configure logging for the application"""
    level = _resolve_level(settings.LOG_LEVEL)
    invalid_level = level is None
    if invalid_level:
        level = logging.INFO
    
    # Create logger
    logger = logging.getLogger("whatsapp_bot")
    logger.setLevel(level)
    
    # Remove existing handlers
    logger.handlers = []
    
    # Create console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    
    # Create formatter
    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    
    # Add formatter to handler
    console_handler.setFormatter(formatter)
    
    # Add handler to logger
    logger.addHandler(console_handler)
    if invalid_level:
        logger.warning("Invalid LOG_LEVEL %r, using INFO", settings.LOG_LEVEL)
    
    return logger


# Global logger instance
logger = setup_logging()
