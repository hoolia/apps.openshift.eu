<?php
// One discovery pass, run by the discovery container next to Matomo.
//
// Reads the Routes of this project that match ROUTE_SELECTOR, gives every host one Matomo
// site and writes, per Route, the ConfigMap matomo-site-<route> with the tracker URL and
// the site id. A web site pulls that ConfigMap itself; Matomo never writes into it.
// It reads and writes only in its own namespace, with its own ServiceAccount.
// Prints no secret.

define( 'PIWIK_INCLUDE_PATH', '/var/www/html' );
define( 'PIWIK_USER_PATH', '/var/www/html' );
define( 'PIWIK_ENABLE_DISPATCH', false );
define( 'PIWIK_ENABLE_ERROR_HANDLER', false );
define( 'PIWIK_ENABLE_SESSION_START', false );

const SA_DIR     = '/var/run/secrets/discovery';
const MANAGED_BY = 'matomo-discovery';

function say( $msg ) {
	fwrite( STDOUT, gmdate( 'Y-m-d\TH:i:s\Z' ) . ' ' . $msg . "\n" );
}

// A call to the Kubernetes API of this cluster; returns array( status, decoded body ).
function k8s( $method, $path, $body = null ) {
	$ch = curl_init( 'https://' . getenv( 'KUBERNETES_SERVICE_HOST' ) . ':' . getenv( 'KUBERNETES_SERVICE_PORT' ) . $path );
	$headers = array(
		'Authorization: Bearer ' . trim( file_get_contents( SA_DIR . '/token' ) ),
		'Accept: application/json',
	);
	if ( null !== $body ) {
		$headers[] = 'Content-Type: application/json';
		curl_setopt( $ch, CURLOPT_POSTFIELDS, json_encode( $body ) );
	}
	curl_setopt_array(
		$ch,
		array(
			CURLOPT_CUSTOMREQUEST  => $method,
			CURLOPT_HTTPHEADER     => $headers,
			CURLOPT_RETURNTRANSFER => true,
			CURLOPT_CAINFO         => SA_DIR . '/ca.crt',
			CURLOPT_TIMEOUT        => 30,
		)
	);
	$out    = curl_exec( $ch );
	$status = curl_getinfo( $ch, CURLINFO_HTTP_CODE );
	curl_close( $ch );
	return array( $status, false === $out ? null : json_decode( $out, true ) );
}

// The ConfigMap a web site reads, written only when it is ours and its content changed.
function publish( $ns, $route, array $data, array $labels ) {
	$name = 'matomo-site-' . $route;
	$path = '/api/v1/namespaces/' . rawurlencode( $ns ) . '/configmaps';
	list( $status, $cm ) = k8s( 'GET', $path . '/' . rawurlencode( $name ) );
	$want = array(
		'apiVersion' => 'v1',
		'kind'       => 'ConfigMap',
		'metadata'   => array(
			'name'   => $name,
			'labels' => $labels,
		),
		'data'       => $data,
	);
	if ( 404 === $status ) {
		list( $status ) = k8s( 'POST', $path, $want );
		return 201 === $status ? 'created' : "create failed ($status)";
	}
	if ( 200 !== $status ) {
		return "read failed ($status)";
	}
	if ( ( $cm['metadata']['labels']['app.kubernetes.io/managed-by'] ?? '' ) !== MANAGED_BY ) {
		// a ConfigMap of that name that someone else made stays as it is
		return 'skipped: exists and is not managed by ' . MANAGED_BY;
	}
	if ( ( $cm['data'] ?? array() ) == $data ) {
		return 'unchanged';
	}
	$want['metadata']['resourceVersion'] = $cm['metadata']['resourceVersion'];
	list( $status ) = k8s( 'PUT', $path . '/' . rawurlencode( $name ), $want );
	return 200 === $status ? 'updated' : "update failed ($status)";
}

$ns       = trim( file_get_contents( SA_DIR . '/namespace' ) );
$selector = getenv( 'ROUTE_SELECTOR' );
$labels   = json_decode( getenv( 'CONFIGMAP_LABELS' ) ?: '{}', true );
$labels['app.kubernetes.io/managed-by'] = MANAGED_BY;

if ( ! is_file( PIWIK_INCLUDE_PATH . '/config/config.ini.php' ) ) {
	say( 'Matomo is not installed yet; nothing to do' );
	exit( 0 );
}
require_once PIWIK_INCLUDE_PATH . '/index.php';
$environment = new \Piwik\Application\Environment( null );
$environment->init();
\Piwik\FrontController::getInstance()->init();
if ( ! \Piwik\SettingsPiwik::isMatomoInstalled() ) {
	say( 'Matomo is not installed yet; nothing to do' );
	exit( 0 );
}

// the tracker: a fixed URL, else the host of Matomo's own Route
$tracker = getenv( 'TRACKER_URL' );
if ( ! $tracker ) {
	list( $status, $own ) = k8s( 'GET', '/apis/route.openshift.io/v1/namespaces/' . rawurlencode( $ns ) . '/routes/' . rawurlencode( getenv( 'MATOMO_ROUTE' ) ) );
	if ( 200 !== $status || empty( $own['spec']['host'] ) ) {
		say( "no tracker URL: Route of Matomo not readable ($status)" );
		exit( 1 );
	}
	$tracker = 'https://' . $own['spec']['host'] . '/';
}
$tracker = rtrim( $tracker, '/' ) . '/';

list( $status, $list ) = k8s( 'GET', '/apis/route.openshift.io/v1/namespaces/' . rawurlencode( $ns ) . '/routes?labelSelector=' . rawurlencode( $selector ) );
if ( 200 !== $status ) {
	say( "routes not readable ($status)" );
	exit( 1 );
}

$failed = false;
\Piwik\Access::doAsSuperUser(
	function () use ( $list, $ns, $tracker, $labels, &$failed ) {
		$sites = \Piwik\Plugins\SitesManager\API::getInstance();
		$ids   = array();
		foreach ( $list['items'] as $route ) {
			$name = $route['metadata']['name'];
			$host = strtolower( $route['spec']['host'] ?? '' );
			if ( '' === $host ) {
				say( "route $name: no host yet" );
				continue;
			}
			$url = 'https://' . $host;
			if ( ! isset( $ids[ $host ] ) ) {
				$found = $sites->getSitesIdFromSiteUrl( $url );
				if ( $found ) {
					$ids[ $host ] = (int) $found[0]['idsite'];
				} else {
					$ids[ $host ] = (int) $sites->addSite( $host, array( $url ) );
					say( "site {$ids[ $host ]} created for $host" );
				}
			}
			$result = publish(
				$ns,
				$name,
				array(
					'MATOMO_URL'      => $tracker,
					'MATOMO_SITE_ID'  => (string) $ids[ $host ],
					'MATOMO_SITE_URL' => $url,
				),
				$labels
			);
			if ( false !== strpos( $result, 'failed' ) ) {
				$failed = true;
			}
			say( "route $name: site {$ids[ $host ]}, ConfigMap matomo-site-$name $result" );
		}
	}
);
exit( $failed ? 1 : 0 );
