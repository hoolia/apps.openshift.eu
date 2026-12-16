<?php
/**
 * Plugin Name: Matomo tracking (from the project's Matomo)
 * Description: Adds the Matomo tracker with the URL and site id that the Matomo of this project published. Placed by the container start only when those settings exist.
 */

defined( 'ABSPATH' ) || exit;

add_action(
	'wp_head',
	function () {
		$url  = getenv( 'MATOMO_URL' );
		$site = (int) getenv( 'MATOMO_SITE_ID' );
		if ( ! $url || $site < 1 || is_admin() ) {
			return;
		}
		$url = trailingslashit( esc_url_raw( $url ) );
		echo "<script>\nvar _paq = window._paq = window._paq || [];\n";
		if ( 'false' !== getenv( 'MATOMO_DISABLE_COOKIES' ) ) {
			echo "_paq.push(['disableCookies']);\n";
		}
		echo "_paq.push(['trackPageView']);\n_paq.push(['enableLinkTracking']);\n";
		echo "(function() {\n";
		echo '  var u = ' . wp_json_encode( $url, JSON_UNESCAPED_SLASHES ) . ";\n";
		echo "  _paq.push(['setTrackerUrl', u + 'matomo.php']);\n";
		echo '  _paq.push([\'setSiteId\', ' . wp_json_encode( (string) $site ) . "]);\n";
		echo "  var d = document, g = d.createElement('script'), s = d.getElementsByTagName('script')[0];\n";
		echo "  g.async = true; g.src = u + 'matomo.js'; s.parentNode.insertBefore(g, s);\n";
		echo "})();\n</script>\n";
	}
);
