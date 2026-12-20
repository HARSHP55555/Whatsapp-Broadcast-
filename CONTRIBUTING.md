# Contributing to WhatsApp Bot Starter

Thank you for your interest in contributing! We welcome contributions from everyone.

## 🤝 How to Contribute

### Reporting Bugs

1. Check if the bug has already been reported in [Issues](https://github.com/botdev-community/whatsapp-bot-starter/issues)
2. If not, create a new issue with:
   - Clear title and description
   - Steps to reproduce
   - Expected vs actual behavior
   - Environment details (Python version, OS, etc.)
   - Any relevant logs or screenshots

### Suggesting Features

1. Open a new issue with the `enhancement` label
2. Describe the feature and why it would be useful
3. Provide examples of how it would work
4. Be open to discussion and feedback

### Code Contributions

1. **Fork the repository**
   ```bash
   git clone https://github.com/your-username/whatsapp-bot-starter.git
   cd whatsapp-bot-starter
   ```

2. **Create a feature branch**
   ```bash
   git checkout -b feature/your-feature-name
   ```

3. **Set up development environment**
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   pip install -r requirements.txt -r requirements-dev.txt
   ```

4. **Make your changes**
   - Write clean, readable code
   - Follow existing code style
   - Add tests for new features
   - Update documentation as needed

5. **Run tests**
   ```bash
   python -m pytest -q
   ```
   The suite needs no network, no MongoDB and no Meta credentials. It uses an in-memory MongoDB (`mongomock-motor`) and a fake Meta server (`tests/fake_meta.py`), and `tests/conftest.py` sets fake credentials. Never call the live Meta API from a test, and never put real tokens in code, tests or `.env.example`.

6. **Commit your changes**
   ```bash
   git add .
   git commit -m "Add feature: description of your feature"
   ```

7. **Push to your fork**
   ```bash
   git push origin feature/your-feature-name
   ```

8. **Create a Pull Request**
   - Go to the original repository
   - Click "New Pull Request"
   - Select your feature branch
   - Describe your changes
   - Link any related issues

## 📝 Code Style

- Follow PEP 8 guidelines
- Use meaningful variable and function names
- Add docstrings to functions and classes
- Keep functions focused and small
- Comment complex logic

## 🧪 Testing

- Write tests for new features
- Ensure all tests pass before submitting PR
- Maintain or improve code coverage

## 📖 Documentation

- Update README.md if you change functionality
- A new setting in `app/config.py` must also appear in `.env.example` and in the README configuration tables (`tests/test_env_docs.py` checks this)
- Add docstrings to new functions/classes
- Update API documentation if needed

## 🔍 Code Review Process

1. Maintainers will review your PR
2. Address any feedback or requested changes
3. Once approved, your PR will be merged
4. Your contribution will be credited in releases

## 💬 Questions?

- Join our [Discussions](https://github.com/botdev-community/community/discussions)
- Open an issue for clarification
- Contact maintainers

## 📜 Code of Conduct

Be respectful, inclusive, and professional in all interactions. We welcome developers of all skill levels.

## 🙏 Thank You!

Every contribution, big or small, helps make this project better for everyone.

---

**Part of [BotDev Community](https://github.com/botdev-community)**
