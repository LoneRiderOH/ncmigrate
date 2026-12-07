<?php
/**
 * ncmigrate helper - runs INSIDE the target Nextcloud (AIO) container as www-data.
 *
 *   php ncmigrate_helper.php /var/www/html < ops.json
 *
 * Input (stdin):  {"ops": [{"op": "...", ...}, ...]}
 * Output:         a single line "NCMIGRATE-RESULT:{"results": [...]}" on stdout.
 *
 * Uses Nextcloud's public APIs wherever possible. Direct SQL is only used for
 * values Nextcloud intentionally offers no API for (pre-hashed passwords,
 * preserving public link tokens, share mount targets).
 */
declare(strict_types=1);

const NCM_MARKER = 'NCMIGRATE-RESULT:';

function ncm_emit(array $data): void {
	fwrite(STDOUT, "\n" . NCM_MARKER . json_encode($data, JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE) . "\n");
}

// Anything Nextcloud prints goes to stderr so it cannot corrupt our result line.
ob_start(static function (string $buf): string {
	if ($buf !== '') {
		fwrite(STDERR, $buf);
	}
	return '';
}, 1);

$root = $argv[1] ?? '/var/www/html';

try {
	chdir($root);
	require_once $root . '/lib/base.php';

	$appManager = \OCP\Server::get(\OCP\App\IAppManager::class);
	if (method_exists($appManager, 'loadApps')) {
		$appManager->loadApps();
	} else {
		\OC_App::loadApps();
	}
	$input = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
} catch (\Throwable $e) {
	ncm_emit(['fatal' => get_class($e) . ': ' . $e->getMessage()]);
	exit(1);
}

final class NcmHelper {
	private \OCP\IUserManager $users;
	private \OCP\IGroupManager $groups;
	private \OCP\IConfig $config;
	private \OCP\IDBConnection $db;

	public function __construct() {
		$this->users = \OCP\Server::get(\OCP\IUserManager::class);
		$this->groups = \OCP\Server::get(\OCP\IGroupManager::class);
		$this->config = \OCP\Server::get(\OCP\IConfig::class);
		$this->db = \OCP\Server::get(\OCP\IDBConnection::class);
	}

	public function run(array $op): array {
		$name = $op['op'] ?? '';
		$method = 'op_' . $name;
		if (!method_exists($this, $method)) {
			return ['ok' => false, 'error' => "unknown op '$name'"];
		}
		try {
			return ['ok' => true] + $this->$method($op);
		} catch (\Throwable $e) {
			return ['ok' => false, 'error' => get_class($e) . ': ' . $e->getMessage()];
		}
	}

	// ------------------------------------------------------------------ info
	private function op_ping(array $op): array {
		return [
			'version' => $this->config->getSystemValueString('version'),
			'datadirectory' => $this->config->getSystemValueString('datadirectory'),
			'dbtype' => $this->config->getSystemValueString('dbtype'),
			'php' => PHP_VERSION,
		];
	}

	private function op_user_exists(array $op): array {
		$user = $this->users->get($op['uid']);
		return ['exists' => $user !== null, 'backend' => $user?->getBackendClassName()];
	}

	private function op_list_users(array $op): array {
		$uids = [];
		$this->users->callForAllUsers(static function (\OCP\IUser $u) use (&$uids) {
			$uids[] = $u->getUID();
		});
		return ['uids' => $uids];
	}

	private function op_list_groups(array $op): array {
		return ['gids' => array_map(static fn ($g) => $g->getGID(), $this->groups->search(''))];
	}

	/**
	 * Register an SSO user (user_oidc / user_saml) under its exact old user id.
	 * These backends keep their users in their own table; Nextcloud then resolves the
	 * user through that backend, and the user's first SSO login maps onto this account
	 * as long as the provider configuration produces the same user id.
	 */
	private function op_provision_sso_user(array $op): array {
		$uid = $op['uid'];
		$map = [
			'OIDC' => ['app' => 'user_oidc', 'table' => 'user_oidc', 'uid' => 'user_id', 'dn' => 'display_name'],
			'SAML' => ['app' => 'user_saml', 'table' => 'user_saml_users', 'uid' => 'uid', 'dn' => 'displayname'],
		];
		$b = $map[$op['backend']] ?? null;
		if ($b === null) {
			throw new \InvalidArgumentException('unsupported backend ' . $op['backend']);
		}
		$appManager = \OCP\Server::get(\OCP\App\IAppManager::class);
		if (!$appManager->isInstalled($b['app']) || !$this->db->tableExists($b['table'])) {
			throw new \RuntimeException("app {$b['app']} is not installed/enabled on the target - "
				. 'install and configure it before the users step');
		}
		if ($this->users->userExists($uid)) {
			return ['created' => false];
		}
		$qb = $this->db->getQueryBuilder();
		$qb->select($b['uid'])->from($b['table'])
			->where($qb->expr()->eq($b['uid'], $qb->createNamedParameter($uid)));
		if ($qb->executeQuery()->fetchOne() !== false) {
			return ['created' => false];
		}
		$qb = $this->db->getQueryBuilder();
		$qb->insert($b['table'])->values([
			$b['uid'] => $qb->createNamedParameter($uid),
			$b['dn'] => $qb->createNamedParameter((string)($op['display_name'] ?? '')),
		])->executeStatement();
		return ['created' => true];
	}

	// ------------------------------------------------------------------ groups
	private function op_ensure_group(array $op): array {
		$gid = $op['gid'];
		$created = false;
		$group = $this->groups->get($gid);
		if ($group === null) {
			$group = $this->groups->createGroup($gid);
			if ($group === null) {
				throw new \RuntimeException("could not create group $gid");
			}
			$created = true;
		}
		$dn = $op['display_name'] ?? null;
		if ($dn && $dn !== $gid && method_exists($group, 'setDisplayName') && $group->getDisplayName() !== $dn) {
			$group->setDisplayName($dn);
		}
		return ['created' => $created];
	}

	// ------------------------------------------------------------------ users
	private function op_ensure_user(array $op): array {
		$uid = $op['uid'];
		$warnings = [];
		$created = false;
		$user = $this->users->get($uid);

		if ($user === null) {
			if (empty($op['create'])) {
				throw new \RuntimeException("user $uid does not exist on target and creation is disabled");
			}
			$random = \OCP\Server::get(\OCP\Security\ISecureRandom::class);
			$tmpPassword = $random->generate(40, \OCP\Security\ISecureRandom::CHAR_ALPHANUMERIC . '!#%&*+-=?@_') . 'aA1!';
			$user = $this->users->createUser($uid, $tmpPassword);
			if (!$user) {
				throw new \RuntimeException("createUser($uid) failed (invalid user id or password policy)");
			}
			$created = true;
		}

		// Password hash (copied verbatim - Nextcloud verifies legacy/bcrypt/argon2 hashes)
		$hash = $op['password_hash'] ?? null;
		if ($hash && ($created || !empty($op['overwrite_password']))) {
			if ($user->getBackendClassName() !== 'Database') {
				$warnings[] = 'password not copied: user backend is ' . $user->getBackendClassName();
			} else {
				$qb = $this->db->getQueryBuilder();
				$qb->update('users')
					->set('password', $qb->createNamedParameter($hash))
					->where($qb->expr()->eq('uid', $qb->createNamedParameter($user->getUID())))
					->executeStatement();
			}
		}

		if (!empty($op['display_name']) && $user->getDisplayName() !== $op['display_name']) {
			if (!$user->setDisplayName($op['display_name'])) {
				$warnings[] = 'display name not set (backend refused)';
			}
		}
		if (array_key_exists('email', $op) && $op['email'] !== null && $op['email'] !== '') {
			try {
				if (method_exists($user, 'setSystemEMailAddress')) {
					$user->setSystemEMailAddress($op['email']);
				} else {
					$user->setEMailAddress($op['email']);
				}
			} catch (\Throwable $e) {
				$warnings[] = 'email "' . $op['email'] . '": ' . $e->getMessage();
			}
		}
		if (!empty($op['quota'])) {
			try {
				$user->setQuota($op['quota']);
			} catch (\Throwable $e) {
				$warnings[] = 'quota: ' . $e->getMessage();
			}
		}

		foreach ($op['groups'] ?? [] as $gid) {
			$group = $this->groups->get($gid) ?? $this->groups->createGroup($gid);
			if ($group && !$group->inGroup($user)) {
				$group->addUser($user);
			}
		}
		$subAdmin = $this->groups->getSubAdmin();
		foreach ($op['subadmin_groups'] ?? [] as $gid) {
			$group = $this->groups->get($gid);
			if ($group && !$subAdmin->isSubAdminOfGroup($user, $group)) {
				$subAdmin->createSubAdmin($user, $group);
			}
		}

		foreach ($op['preferences'] ?? [] as [$app, $key, $value]) {
			try {
				$this->config->setUserValue($user->getUID(), $app, $key, (string)$value);
			} catch (\Throwable $e) {
				$warnings[] = "preference $app/$key: " . $e->getMessage();
			}
		}

		if (!empty($op['account'])) {
			$warnings = array_merge($warnings, $this->importAccount($user, $op['account']));
		}

		if (!empty($op['avatar_b64'])) {
			try {
				$avatar = \OCP\Server::get(\OCP\IAvatarManager::class)->getAvatar($user->getUID());
				$avatar->set(base64_decode($op['avatar_b64']));
			} catch (\Throwable $e) {
				$warnings[] = 'avatar: ' . $e->getMessage();
			}
		}

		// Disable last so the steps above are not blocked for disabled accounts
		if (array_key_exists('enabled', $op) && $user->isEnabled() !== (bool)$op['enabled']) {
			$user->setEnabled((bool)$op['enabled']);
		}

		return ['created' => $created, 'warnings' => $warnings];
	}

	private function importAccount(\OCP\IUser $user, array $data): array {
		$warnings = [];
		$am = \OCP\Server::get(\OCP\Accounts\IAccountManager::class);
		$legacyScopes = [
			'private' => 'v2-local',
			'contacts' => 'v2-federated',
			'public' => 'v2-published',
		];
		// Display name / email are handled through IUser above
		$skip = ['displayname', 'email', 'avatar'];
		foreach ($data as $name => $prop) {
			if (in_array($name, $skip, true) || !is_array($prop) || !array_key_exists('value', $prop)) {
				continue;
			}
			$value = (string)($prop['value'] ?? '');
			$scope = (string)($prop['scope'] ?? 'v2-local');
			$scope = $legacyScopes[$scope] ?? $scope;
			$verified = (string)($prop['verified'] ?? '0');
			try {
				$account = $am->getAccount($user);
				$account->setProperty($name, $value, $scope, $verified);
				$am->updateAccount($account);
			} catch (\Throwable $e) {
				if ($value !== '') {
					$warnings[] = "account property $name: " . $e->getMessage();
				}
			}
		}
		return $warnings;
	}

	// ------------------------------------------------------------------ calendars
	private function caldav(): \OCA\DAV\CalDAV\CalDavBackend {
		return \OCP\Server::get(\OCA\DAV\CalDAV\CalDavBackend::class);
	}

	private function op_import_calendar(array $op): array {
		$cal = $this->caldav();
		$principal = 'principals/users/' . $op['uid'];
		$uri = $op['uri'];
		$existing = $cal->getCalendarByUri($principal, $uri);
		$created = false;
		if ($existing) {
			$calendarId = (int)$existing['id'];
		} else {
			$p = $op['props'] ?? [];
			$props = [];
			if (!empty($p['displayname'])) {
				$props['{DAV:}displayname'] = $p['displayname'];
			}
			if (!empty($p['color'])) {
				$props['{http://apple.com/ns/ical/}calendar-color'] = $p['color'];
			}
			if (isset($p['order']) && $p['order'] !== null) {
				$props['{http://apple.com/ns/ical/}calendar-order'] = (int)$p['order'];
			}
			if (!empty($p['description'])) {
				$props['{urn:ietf:params:xml:ns:caldav}calendar-description'] = $p['description'];
			}
			if (!empty($p['timezone'])) {
				$props['{urn:ietf:params:xml:ns:caldav}calendar-timezone'] = $p['timezone'];
			}
			if (!empty($p['components'])) {
				$props['{urn:ietf:params:xml:ns:caldav}supported-calendar-component-set'] =
					new \Sabre\CalDAV\Xml\Property\SupportedCalendarComponentSet(
						array_values(array_filter(explode(',', $p['components']))));
			}
			if (isset($p['transparent']) && $p['transparent'] !== null) {
				$props['{urn:ietf:params:xml:ns:caldav}schedule-calendar-transp'] =
					new \Sabre\CalDAV\Xml\Property\ScheduleCalendarTransp(((int)$p['transparent']) ? 'transparent' : 'opaque');
			}
			$calendarId = (int)$cal->createCalendar($principal, $uri, $props);
			$created = true;
		}

		$imported = $skipped = 0;
		$errors = [];
		foreach ($op['objects'] ?? [] as $obj) {
			try {
				if ($cal->getCalendarObject($calendarId, $obj['uri']) !== null) {
					$skipped++;
					continue;
				}
				$cal->createCalendarObject($calendarId, $obj['uri'], $obj['data']);
				$imported++;
			} catch (\Throwable $e) {
				if (count($errors) < 50) {
					$errors[] = $obj['uri'] . ': ' . $e->getMessage();
				}
			}
		}
		return ['created' => $created, 'imported' => $imported, 'skipped' => $skipped,
			'failed' => count($op['objects'] ?? []) - $imported - $skipped, 'errors' => $errors];
	}

	private function op_import_subscription(array $op): array {
		$cal = $this->caldav();
		$principal = 'principals/users/' . $op['uid'];
		foreach ($cal->getSubscriptionsForUser($principal) as $sub) {
			if ($sub['uri'] === $op['uri']) {
				return ['created' => false];
			}
		}
		$p = $op['props'];
		$props = ['{http://calendarserver.org/ns/}source' => new \Sabre\DAV\Xml\Property\Href($p['source'])];
		$map = [
			'displayname' => '{DAV:}displayname',
			'color' => '{http://apple.com/ns/ical/}calendar-color',
			'order' => '{http://apple.com/ns/ical/}calendar-order',
			'refreshrate' => '{http://apple.com/ns/ical/}refreshrate',
			'striptodos' => '{http://calendarserver.org/ns/}subscribed-strip-todos',
			'stripalarms' => '{http://calendarserver.org/ns/}subscribed-strip-alarms',
			'stripattachments' => '{http://calendarserver.org/ns/}subscribed-strip-attachments',
		];
		foreach ($map as $k => $dav) {
			if (isset($p[$k]) && $p[$k] !== null && $p[$k] !== '') {
				$props[$dav] = $p[$k];
			}
		}
		$cal->createSubscription($principal, $op['uri'], $props);
		return ['created' => true];
	}

	// ------------------------------------------------------------------ contacts
	private function op_import_addressbook(array $op): array {
		$card = \OCP\Server::get(\OCA\DAV\CardDAV\CardDavBackend::class);
		$principal = 'principals/users/' . $op['uid'];
		$existing = $card->getAddressBooksByUri($principal, $op['uri']);
		$created = false;
		if ($existing) {
			$abId = (int)$existing['id'];
		} else {
			$props = [];
			if (!empty($op['props']['displayname'])) {
				$props['{DAV:}displayname'] = $op['props']['displayname'];
			}
			if (!empty($op['props']['description'])) {
				$props['{urn:ietf:params:xml:ns:carddav}addressbook-description'] = $op['props']['description'];
			}
			$card->createAddressBook($principal, $op['uri'], $props);
			$abId = (int)$card->getAddressBooksByUri($principal, $op['uri'])['id'];
			$created = true;
		}

		$imported = $skipped = 0;
		$errors = [];
		foreach ($op['cards'] ?? [] as $c) {
			try {
				if ($card->getCard($abId, $c['uri'])) {
					$skipped++;
					continue;
				}
				$card->createCard($abId, $c['uri'], $c['data']);
				$imported++;
			} catch (\Throwable $e) {
				if (count($errors) < 50) {
					$errors[] = $c['uri'] . ': ' . $e->getMessage();
				}
			}
		}
		return ['created' => $created, 'imported' => $imported, 'skipped' => $skipped,
			'failed' => count($op['cards'] ?? []) - $imported - $skipped, 'errors' => $errors];
	}

	// ------------------------------------------------------------------ shares
	private function op_create_share(array $op): array {
		$sm = \OCP\Server::get(\OCP\Share\IManager::class);
		$rootFolder = \OCP\Server::get(\OCP\Files\IRootFolder::class);
		$type = (int)$op['share_type'];
		$owner = $op['owner'];
		$initiator = $op['initiator'] ?: $owner;

		$ownerFolder = $rootFolder->getUserFolder($owner);
		$node = $ownerFolder->get($op['path']);
		$sharer = $owner;
		if ($initiator !== $owner && $this->users->userExists($initiator)) {
			// Re-share: the node must be resolved in the initiator's view
			$nodes = $rootFolder->getUserFolder($initiator)->getById($node->getId());
			if (!empty($nodes)) {
				$node = $nodes[0];
				$sharer = $initiator;
			}
		}

		// Idempotency: skip shares that already exist
		$token = $op['token'] ?? null;
		if ($token && in_array($type, [\OCP\Share\IShare::TYPE_LINK, \OCP\Share\IShare::TYPE_EMAIL], true)) {
			try {
				$sm->getShareByToken($token);
				return ['created' => false, 'reason' => 'token exists'];
			} catch (\OCP\Share\Exceptions\ShareNotFound $e) {
			}
		}
		if (in_array($type, [\OCP\Share\IShare::TYPE_USER, \OCP\Share\IShare::TYPE_GROUP], true)) {
			foreach ($sm->getSharesBy($sharer, $type, $node, false, -1) as $s) {
				if ($s->getSharedWith() === $op['share_with']) {
					return ['created' => false, 'reason' => 'already shared'];
				}
			}
		}

		$share = $sm->newShare();
		$share->setNode($node)
			->setShareType($type)
			->setSharedBy($sharer)
			->setShareOwner($node->getOwner()?->getUID() ?? $owner)
			->setPermissions((int)$op['permissions']);
		if (!empty($op['share_with'])) {
			$share->setSharedWith($op['share_with']);
		}
		if (!empty($op['expiration'])) {
			$share->setExpirationDate(new \DateTime($op['expiration']));
		}
		if (!empty($op['label']) && method_exists($share, 'setLabel')) {
			$share->setLabel($op['label']);
		}
		if (!empty($op['note'])) {
			$share->setNote($op['note']);
		}
		if (!empty($op['hide_download'])) {
			$share->setHideDownload(true);
		}
		if (!empty($op['password'])) {
			// Placeholder satisfying password policies; replaced by the original hash below.
			$random = \OCP\Server::get(\OCP\Security\ISecureRandom::class);
			$share->setPassword($random->generate(32, \OCP\Security\ISecureRandom::CHAR_ALPHANUMERIC) . 'aA1!');
		}
		if (!empty($op['attributes']) && method_exists($share, 'newAttributes')) {
			$attrs = json_decode($op['attributes'], true);
			if (is_array($attrs)) {
				$sa = $share->newAttributes();
				foreach ($attrs as $a) {
					$val = $a['value'] ?? $a['enabled'] ?? null;
					if (isset($a['scope'], $a['key'])) {
						$sa->setAttribute($a['scope'], $a['key'], $val);
					}
				}
				$share->setAttributes($sa);
			}
		}
		if (!empty($op['suppress_mail']) && method_exists($share, 'setMailSend')) {
			$share->setMailSend(false);
		}

		$share = $sm->createShare($share);
		$id = (int)$share->getId();

		// Restore values that the share manager regenerates
		$fix = [];
		if ($token && in_array($type, [\OCP\Share\IShare::TYPE_LINK, \OCP\Share\IShare::TYPE_EMAIL], true)) {
			$fix['token'] = $token;
		}
		if (!empty($op['password'])) {
			$fix['password'] = $op['password'];
		}
		if (isset($op['accepted']) && $op['accepted'] !== null && $type === \OCP\Share\IShare::TYPE_USER) {
			$fix['accepted'] = (int)$op['accepted'];
		}
		if (!empty($op['stime'])) {
			$fix['stime'] = (int)$op['stime'];
		}
		if (!empty($op['file_target']) && in_array($type, [\OCP\Share\IShare::TYPE_USER, \OCP\Share\IShare::TYPE_GROUP], true)) {
			$parent = dirname($op['file_target']);
			$ok = $parent === '/' || $parent === '.';
			if (!$ok && $type === \OCP\Share\IShare::TYPE_USER) {
				try {
					$ok = $rootFolder->getUserFolder($op['share_with'])->nodeExists($parent);
				} catch (\Throwable $e) {
					$ok = false;
				}
			}
			if ($ok) {
				$fix['file_target'] = $op['file_target'];
			}
		}
		if ($fix) {
			$qb = $this->db->getQueryBuilder();
			$qb->update('share');
			foreach ($fix as $col => $val) {
				$qb->set($col, $qb->createNamedParameter($val, is_int($val) ? \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT : \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_STR));
			}
			$qb->where($qb->expr()->eq('id', $qb->createNamedParameter($id, \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT)))
				->executeStatement();
		}
		return ['created' => true, 'id' => $id];
	}

	// ------------------------------------------------------------------ verification
	private function op_user_stats(array $op): array {
		$uid = $op['uid'];
		$out = ['files' => null, 'bytes' => null, 'calendar_objects' => 0, 'cards' => 0];

		$qb = $this->db->getQueryBuilder();
		$qb->select('numeric_id')->from('storages')
			->where($qb->expr()->eq('id', $qb->createNamedParameter('home::' . $uid)));
		$storage = $qb->executeQuery()->fetchOne();

		$qb = $this->db->getQueryBuilder();
		$qb->select('id')->from('mimetypes')
			->where($qb->expr()->eq('mimetype', $qb->createNamedParameter('httpd/unix-directory')));
		$dirMime = $qb->executeQuery()->fetchOne();

		if ($storage !== false) {
			$qb = $this->db->getQueryBuilder();
			$qb->select($qb->func()->count('*', 'cnt'))
				->selectAlias($qb->func()->sum('size'), 'total')
				->from('filecache')
				->where($qb->expr()->eq('storage', $qb->createNamedParameter((int)$storage, \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT)))
				->andWhere($qb->expr()->like('path', $qb->createNamedParameter($this->db->escapeLikeParameter('files/') . '%')));
			if ($dirMime !== false) {
				$qb->andWhere($qb->expr()->neq('mimetype', $qb->createNamedParameter((int)$dirMime, \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT)));
			}
			$row = $qb->executeQuery()->fetch();
			$out['files'] = (int)$row['cnt'];
			$out['bytes'] = (int)$row['total'];
		}

		$principal = 'principals/users/' . $uid;
		$cal = $this->caldav();
		$skipCal = $op['skip_calendar_uris'] ?? [];
		foreach ($cal->getCalendarsForUser($principal) as $c) {
			if (isset($c['{http://owncloud.org/ns}owner-principal']) && $c['{http://owncloud.org/ns}owner-principal'] !== $principal) {
				continue; // shared with the user, not owned
			}
			if (in_array($c['uri'], $skipCal, true)) {
				continue;
			}
			$out['calendar_objects'] += count($cal->getCalendarObjects((int)$c['id']));
		}
		$card = \OCP\Server::get(\OCA\DAV\CardDAV\CardDavBackend::class);
		$skipAb = $op['skip_addressbook_uris'] ?? [];
		foreach ($card->getAddressBooksForUser($principal) as $ab) {
			if (isset($ab['{http://owncloud.org/ns}owner-principal']) && $ab['{http://owncloud.org/ns}owner-principal'] !== $principal) {
				continue;
			}
			if (in_array($ab['uri'], $skipAb, true)) {
				continue;
			}
			$out['cards'] += count($card->getCards((int)$ab['id']));
		}
		return $out;
	}
}

$helper = new NcmHelper();
$results = [];
foreach ($input['ops'] ?? [] as $op) {
	$results[] = $helper->run($op);
}
ob_end_flush();
ncm_emit(['results' => $results]);
