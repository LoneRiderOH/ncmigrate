import unittest

from ncmigrate.config import _split_dbhost
from ncmigrate.phpconfig import PhpConfigError, parse_config_php

SAMPLE = r"""<?php
// Nextcloud config
$CONFIG = array (
  'instanceid' => 'oc8x2kf9a1',
  'passwordsalt' => 'abc\'def',
  'trusted_domains' =>
  array (
    0 => 'cloud.example.com',
    1 => '192.168.1.10',
  ),
  'datadirectory' => '/var/www/nextcloud/data',
  'dbtype' => 'mysql',
  'version' => '25.0.13.2',
  'dbhost' => 'localhost:3306',
  'dbtableprefix' => 'oc_',
  'mysql.utf8mb4' => true,
  'maintenance' => false,
  'mail_smtpport' => '587',
  'mail_smtptimeout' => 30,
  'loglevel' => 2,
  'memcache.locking' => '\\OC\\Memcache\\Redis',
  "dq" => "line\nnext",
  'redis' => [ 'host' => '/run/redis.sock', 'port' => 0, ],
  /* block
     comment */
  'nothing' => null,
  'float' => 1.5,
  'app_install_overwrite' => array(),
);
"""


class PhpConfigTest(unittest.TestCase):
    def test_parse_sample(self):
        c = parse_config_php(SAMPLE)
        self.assertEqual(c["instanceid"], "oc8x2kf9a1")
        self.assertEqual(c["passwordsalt"], "abc'def")
        self.assertEqual(c["trusted_domains"], ["cloud.example.com", "192.168.1.10"])
        self.assertIs(c["mysql.utf8mb4"], True)
        self.assertIs(c["maintenance"], False)
        self.assertEqual(c["mail_smtptimeout"], 30)
        self.assertEqual(c["memcache.locking"], "\\OC\\Memcache\\Redis")
        self.assertEqual(c["dq"], "line\nnext")
        self.assertEqual(c["redis"], {"host": "/run/redis.sock", "port": 0})
        self.assertIsNone(c["nothing"])
        self.assertEqual(c["float"], 1.5)
        self.assertEqual(c["app_install_overwrite"], [])

    def test_no_config(self):
        with self.assertRaises(PhpConfigError):
            parse_config_php("<?php $FOO = array();")

    def test_dbhost(self):
        self.assertEqual(_split_dbhost("localhost", "mysql"), ("localhost", None, None))
        self.assertEqual(_split_dbhost("db:3307", "mysql"), ("db", 3307, None))
        self.assertEqual(_split_dbhost("localhost:/run/mysqld/mysqld.sock", "mysql"),
                         ("localhost", None, "/run/mysqld/mysqld.sock"))
        self.assertEqual(_split_dbhost("[::1]:5432", "pgsql"), ("::1", 5432, None))


if __name__ == "__main__":
    unittest.main()
