import unittest
from types import SimpleNamespace
from unittest.mock import patch

from automation import BrowserTask, REGISTER_URL


class RegistrationPacingTests(unittest.TestCase):
    def test_each_registration_action_has_a_bounded_pause(self):
        events = []

        class Field:
            def __init__(self, selector):
                self.selector = selector

            def fill(self, value):
                events.append(('fill', self.selector, value))

            def check(self):
                events.append(('check', self.selector))

        class Page:
            def goto(self, url, wait_until):
                events.append(('open', url, wait_until))

            def locator(self, selector):
                return Field(selector)

            def bring_to_front(self):
                events.append(('front',))

        class Control:
            def checkpoint(self):
                pass

            def sleep(self, seconds, page):
                events.append(('wait', seconds))

        task = BrowserTask.__new__(BrowserTask)
        task.account = SimpleNamespace(email='test@example.com')
        task.tvb = Page()
        task.control = Control()
        delays = [2, 2.4, 3, 3.3, 3.7, 4]
        with patch('automation.random.uniform', side_effect=delays), patch('automation.guard'):
            task.fill_registration('Example123', paced=True)

        self.assertEqual(events, [
            ('wait', 2), ('open', REGISTER_URL, 'domcontentloaded'),
            ('wait', 2.4), ('fill', '#loginEmail', 'test@example.com'),
            ('wait', 3), ('fill', '#loginNewpw', 'Example123'),
            ('wait', 3.3), ('fill', '#loginConfirmpw', 'Example123'),
            ('wait', 3.7), ('check', '#readTC'),
            ('wait', 4), ('check', '#acceptPromo'), ('front',),
        ])
