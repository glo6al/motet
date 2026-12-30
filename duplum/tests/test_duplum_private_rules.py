"""Private-file permission rules, independent of the Motet host."""
import unittest
import os
from pathlib import PureWindowsPath
from unittest.mock import patch
from duplum import private_storage as ps


class PathLikeRule(unittest.TestCase):
    def test_windows_folder_paths_accept_pathlike_before_the_same_raw_checks(self):
        with patch.object(ps, 'WIN', True):
            self.assertEqual(ps._absolute(PureWindowsPath('C:/fictional/state')), 'C:\\fictional\\state')
            for text in ('//fictional/share', 'C:/fictional/name:stream', 'C:/fictional/NUL.txt', 'C:/fictional/name.'):
                with self.subTest(path=text), self.assertRaises(ps.PrivateStorageError):
                    ps._absolute(PureWindowsPath(text))

    def test_private_folder_creation_passes_native_text_to_windows(self):
        path = PureWindowsPath('C:/fictional/state')
        with patch.object(ps, 'WIN', True), patch.object(ps, 'windows_security') as create:
            ps.make_private_folder(path)
        create.assert_called_once_with(os.fspath(path), True, True)

def reason(test, call, expected, subject='file'):
    with test.assertRaises(ps.PrivateStorageError) as raised:
        call()
    test.assertEqual((raised.exception.reason, raised.exception.subject), (expected, subject))
    return raised.exception



class AccessListRule(unittest.TestCase):
    """The Windows decision, fed collected descriptors; runs on every system."""
    USER = 'S-1-5-21-1-2-3-1001'

    def test_owner_must_be_this_user(self):
        with self.assertRaisesRegex(OSError, '^nonprivate storage owner$'):
            ps.acl_verdict(False, True, True, [(0, self.USER, True)], False)

    def test_private_file_names_only_this_user_and_system_and_is_protected(self):
        ps.acl_verdict(True, True, True, [(0, ps.SYSTEM_SID, False), (0, self.USER, True)], False)
        for aces in ([(0, ps.ADMINISTRATORS_SID, False)], [(0, ps.OWNER_RIGHTS_SID, False)],
                     [(0, 'S-1-1-0', False)], [(0, 'S-1-5-32-545', False)], [(1, self.USER, True)]):
            with self.subTest(aces=aces), self.assertRaisesRegex(OSError, '^private storage unavailable$'):
                ps.acl_verdict(True, True, True, [(0, self.USER, True)] + aces, False)
        with self.assertRaises(ps.PrivateStorageError) as raised:
            ps.acl_verdict(True, True, False, [(0, self.USER, True)], False)   # follows its folder's list
        self.assertEqual(raised.exception.reason, 'access')
        with self.assertRaises(ps.PrivateStorageError):
            ps.acl_verdict(True, False, True, [], False)                        # no list at all grants everyone

    def test_private_folder_may_also_name_administrators_and_owner_rights(self):
        ps.acl_verdict(True, True, False, [(0, ps.SYSTEM_SID, False), (0, ps.ADMINISTRATORS_SID, False),
                                           (0, ps.OWNER_RIGHTS_SID, False), (0, self.USER, True)], True)
        for sid in ('S-1-1-0', 'S-1-5-32-545', 'S-1-5-11'):
            with self.subTest(sid=sid), self.assertRaises(ps.PrivateStorageError):
                ps.acl_verdict(True, True, False, [(0, self.USER, True), (0, sid, False)], True)
        with self.assertRaises(ps.PrivateStorageError):
            ps.acl_verdict(True, True, True, [(0, self.USER, True), (1, 'S-1-1-0', False)], True)



class WriteRule(unittest.TestCase):
    """acl_write_verdict ("nobody else can change this"), fed collected descriptors; runs on every system."""
    USER, OTHER, USERS = 'S-1-5-21-1-2-3-1001', 'S-1-5-21-1-2-3-1002', 'S-1-5-32-545'
    FULL, READ = 0x1F01FF, 0x1200A9                     # full control; read and execute

    def ace(self, sid, mask, ace_type=0, flags=0):
        return (ace_type, flags, mask, sid, sid == self.USER)

    def profile(self):
        """A typical folder under the user's profile: SYSTEM, Administrators and the user, each inherited."""
        return [self.ace(ps.SYSTEM_SID, self.FULL, flags=0x13), self.ace(ps.ADMINISTRATORS_SID, self.FULL, flags=0x13),
                self.ace(self.USER, self.FULL, flags=0x13)]

    def test_the_owner_must_be_this_user_or_with_system_owned_the_system(self):
        ps.acl_write_verdict(self.USER, True, True, self.profile())
        reason(self, lambda: ps.acl_write_verdict(ps.ADMINISTRATORS_SID, False, True, self.profile()), 'owner')
        for owner in (ps.SYSTEM_SID, ps.ADMINISTRATORS_SID, ps.TRUSTED_INSTALLER_SID):
            ps.acl_write_verdict(owner, False, True, [], system_owned=True)
        reason(self, lambda: ps.acl_write_verdict(self.USER, True, True, [], system_owned=True), 'owner')
        reason(self, lambda: ps.acl_write_verdict(self.OTHER, False, True, [], system_owned=True), 'owner')

    def test_anyone_else_with_a_change_right_is_refused_and_readers_are_not(self):
        ps.acl_write_verdict(self.USER, True, True, self.profile() + [self.ace(self.USERS, self.READ), self.ace(ps.OWNER_RIGHTS_SID, self.FULL)])
        for mask in (0x2, 0x4, 0x10, 0x40, 0x100, 0x10000, 0x40000, 0x80000, 0x10000000, 0x40000000):
            for sid in (self.OTHER, self.USERS, 'S-1-5-11', 'S-1-1-0', 'S-1-3-0'):
                with self.subTest(mask=hex(mask), sid=sid):
                    aces = self.profile() + [self.ace(sid, mask)]
                    reason(self, lambda: ps.acl_write_verdict(self.USER, True, True, aces), 'access')
        reason(self, lambda: ps.acl_write_verdict(self.USER, True, False, []), 'access')   # no list grants everything

    def test_deny_and_inherit_only_entries_are_passed_over_and_other_types_refused(self):
        ps.acl_write_verdict(self.USER, True, True, self.profile() + [self.ace('S-1-1-0', self.FULL, ace_type=1)])
        creator_owner = self.ace('S-1-3-0', 0x10000000, flags=0x8 | 0x3)     # inherit only: applies to children
        ps.acl_write_verdict(self.USER, True, True, self.profile() + [creator_owner])
        for entry in ((5, 0, 0x2, None, False), (9, 0, 0x1, None, False)):   # object and callback allow entries
            with self.subTest(ace_type=entry[0]):
                reason(self, lambda: ps.acl_write_verdict(self.USER, True, True, [entry]), 'access')

    def test_a_system_program_may_be_changed_by_the_system_only(self):
        program = [self.ace(ps.TRUSTED_INSTALLER_SID, self.FULL), self.ace(ps.SYSTEM_SID, self.READ),
                   self.ace(ps.ADMINISTRATORS_SID, self.READ), self.ace(self.USERS, self.READ)]
        ps.acl_write_verdict(ps.TRUSTED_INSTALLER_SID, False, True, program, system_owned=True)
        ps.acl_write_verdict(ps.ADMINISTRATORS_SID, False, True, program + [self.ace(ps.SYSTEM_SID, self.FULL)], system_owned=True)
        reason(self, lambda: ps.acl_write_verdict(ps.TRUSTED_INSTALLER_SID, False, True,
                                                  program + [self.ace(self.USER, 0x2)], system_owned=True), 'access')



class CompanionRule(unittest.TestCase):
    """companion_verdict: SQLite's journal takes the creating token's default owner and the folder's list."""
    USER = 'S-1-5-21-1-2-3-1001'

    def test_owner_may_be_this_user_administrators_or_system(self):
        aces = [(0, ps.SYSTEM_SID, False), (0, self.USER, True)]
        ps.companion_verdict(self.USER, True, True, aces)
        for owner in (ps.ADMINISTRATORS_SID, ps.SYSTEM_SID):
            ps.companion_verdict(owner, False, True, aces)
        for owner in ('S-1-5-21-1-2-3-1002', ps.TRUSTED_INSTALLER_SID, 'S-1-1-0'):
            with self.subTest(owner=owner):
                reason(self, lambda: ps.companion_verdict(owner, False, True, aces), 'owner')

    def test_the_folder_rule_applies_to_the_list(self):
        inherited = [(0, ps.SYSTEM_SID, False), (0, ps.ADMINISTRATORS_SID, False), (0, self.USER, True),
                     (0, ps.OWNER_RIGHTS_SID, False)]
        ps.companion_verdict(ps.ADMINISTRATORS_SID, False, True, inherited)        # need not be protected
        for extra in ((0, 'S-1-1-0', False), (0, 'S-1-5-32-545', False), (1, 'S-1-1-0', False)):
            with self.subTest(entry=extra):
                reason(self, lambda: ps.companion_verdict(self.USER, True, True, inherited + [extra]), 'access')
        reason(self, lambda: ps.companion_verdict(self.USER, True, False, []), 'access')



class Errors(unittest.TestCase):
    def test_refusals_are_oserrors_with_fixed_words(self):
        error = ps.PrivateStorageError('private storage unavailable', 'nonsense', 'folder')
        self.assertIsInstance(error, OSError)
        self.assertEqual((str(error), error.reason, error.subject), ('private storage unavailable', 'unavailable', 'folder'))



if __name__ == '__main__':
    unittest.main()
