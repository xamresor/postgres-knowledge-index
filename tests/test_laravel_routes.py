#!/usr/bin/env python3
"""The route table of a Laravel app read from its route files, without running PHP
(bin/lang/laravel_routes.py). On three real apps it found 232 of the 233 routes artisan lists (the one
missing: the broadcasting route the framework adds itself)."""
from __future__ import annotations

import os
import tempfile
import unittest

from _kitest import BIN  # noqa: F401

from lang import laravel_routes as lr

API = r"""<?php
use App\Http\Controllers\ClientController;
use App\Http\Controllers\Admin\ReportController as Reports;
use Illuminate\Support\Facades\Route;

// Route::get('commented', [ClientController::class, 'nope']);
/* Route::get('also/commented',
   [ClientController::class, 'nope']); */
Route::post('v1/login', [ClientController::class, 'login'])->name('login')->middleware('throttle:login');

Route::group(['middleware' => ['auth', 'token'], 'prefix' => 'v1', 'as' => 'api.'], function () {
    Route::resource('clients', ClientController::class);
    Route::apiResource('bank_accounts', BankAccountController::class)->only(['index', 'show']);
    Route::put('clients/{client}/upload', [ClientController::class, 'upload'])->name('clients.upload');
    Route::prefix('reports')->middleware('admin')->group(function () {
        Route::get('sales', [Reports::class, 'sales']);
        Route::match(['get', 'post'], 'tax', 'ReportController@tax');
    });
    Route::controller(ClientController::class)->group(function () {
        Route::post('clients/bulk', 'bulk');
    });
    Route::get('me', MeController::class);
    Route::get('ping', function () { return 'pong'; });
});
"""


class StaticRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = tmp.name
        os.makedirs(os.path.join(self.app, "routes"))
        os.makedirs(os.path.join(self.app, "app/Providers"))
        with open(os.path.join(self.app, "routes/api.php"), "w") as f:
            f.write(API)
        with open(os.path.join(self.app, "routes/console.php"), "w") as f:
            f.write("<?php Route::get('never', fn () => 1);\n")
        with open(os.path.join(self.app, "app/Providers/RouteServiceProvider.php"), "w") as f:
            f.write("<?php Route::prefix('api')->middleware('api')->group(base_path('routes/api.php'));\n")
        self.rows = lr.static_routes(self.app)
        self.by = {(r["method"], r["uri"]): r for r in self.rows}

    def test_plain_route_with_file_prefix_name_and_middleware(self):
        r = self.by[("POST", "api/v1/login")]
        self.assertEqual(r["action"], "App\\Http\\Controllers\\ClientController@login")
        self.assertEqual(r["middleware"], ["throttle:login"])
        self.assertEqual(r["path"], "routes/api.php:9")

    def test_comments_and_console_routes_are_not_routes(self):
        uris = {r["uri"] for r in self.rows}
        self.assertNotIn("api/commented", uris)
        self.assertNotIn("api/also/commented", uris)
        self.assertNotIn("never", uris)

    def test_resource_and_api_resource(self):
        self.assertEqual(self.by[("GET|HEAD", "api/v1/clients/{client}/edit")]["action"],
                         "App\\Http\\Controllers\\ClientController@edit")
        self.assertIn(("DELETE", "api/v1/clients/{client}"), self.by)
        self.assertIn(("GET|HEAD", "api/v1/bank_accounts/{bank_account}"), self.by)
        self.assertNotIn(("POST", "api/v1/bank_accounts"), self.by)        # only index and show
        self.assertEqual(self.by[("GET|HEAD", "api/v1/clients")]["name"], "api.clients.index")

    def test_nested_groups_alias_string_action_and_middleware(self):
        r = self.by[("GET|HEAD", "api/v1/reports/sales")]
        self.assertEqual(r["action"], "App\\Http\\Controllers\\Admin\\ReportController@sales")
        self.assertEqual(r["middleware"], ["auth", "token", "admin"])
        self.assertEqual(self.by[("GET|HEAD|POST", "api/v1/reports/tax")]["action"],
                         "App\\Http\\Controllers\\ReportController@tax")

    def test_controller_group_invokable_and_closure(self):
        self.assertEqual(self.by[("POST", "api/v1/clients/bulk")]["action"],
                         "App\\Http\\Controllers\\ClientController@bulk")
        self.assertEqual(self.by[("GET|HEAD", "api/v1/me")]["action"], "App\\Http\\Controllers\\MeController")
        self.assertEqual(self.by[("GET|HEAD", "api/v1/ping")]["action"], "Closure")

    def test_bootstrap_with_routing_gives_the_api_prefix(self):
        os.remove(os.path.join(self.app, "app/Providers/RouteServiceProvider.php"))
        os.makedirs(os.path.join(self.app, "bootstrap"))
        with open(os.path.join(self.app, "bootstrap/app.php"), "w") as f:
            f.write("<?php return Application::configure()->withRouting(\n"
                    "    web: __DIR__.'/../routes/web.php', api: __DIR__.'/../routes/api.php',\n)->create();\n")
        self.assertIn(("POST", "api/v1/login"), {(r["method"], r["uri"]) for r in lr.static_routes(self.app)})


if __name__ == "__main__":
    unittest.main()
