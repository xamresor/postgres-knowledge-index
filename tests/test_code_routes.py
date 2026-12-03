#!/usr/bin/env python3
"""Route tables of Go and Python apps read from their source, without building or running them
(bin/lang/go_routes.py, bin/lang/py_routes.py), and the frontend call shapes that reach them
(bin/lang/js_ts.py). On Gitea the Go reader found 1506 routes (555 of the 564 its OpenAPI file lists); on
Zulip the Python reader found 620."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

from _kitest import BIN

from lang import dotnet_routes, go_routes, java_routes, js_ts, py_routes, rust_routes

GO_INIT = """package routers

import (
	"net/http"

	apiv1 "example.com/app/routers/api/v1"
	"example.com/app/modules/web"
)

// r.Get("/commented", nope)
func NormalRoutes() *web.Router {
	r := web.NewRouter()
	r.Mount("/api/v1", apiv1.Routes())
	r.Get("/healthz", http.NotFound)
	return r
}
"""

GO_API = """package v1

import (
	"example.com/app/modules/web"
	"example.com/app/routers/api/v1/repo"
)

func Routes() *web.Router {
	m := web.NewRouter()
	m.Group("/repos", func() {
		m.Get("/search", repo.Search)
		m.Group("/{owner}/{repo}", func() {
			m.Combo("").Get(reqRepoReader(), repo.Get).
				Delete(reqToken(), repo.Delete)
			m.Post("/transfer", reqToken(), bind(Opts{}), repo.Transfer)
			addHookRoutes(m)
		}, reqToken())
	})
	m.Methods("GET, OPTIONS", "/version", misc.Version)
	return m
}

func addHookRoutes(m *web.Router) {
	m.Group("/hooks", func() {
		m.Get("", repo.ListHooks)
	})
}

func notRoutes(cache Cache) {
	cache.Get("/key", value)
}
"""

GO_GIN = """package main

import "github.com/gin-gonic/gin"

func main() {
	r := gin.Default()
	v1 := r.Group("/v1")
	{
		v1.GET("/users/:id", getUser)
		v1.POST("/users", authMiddleware, createUser)
	}
	http.HandleFunc("DELETE /items/{id}", deleteItem)
	r.Run()
}
"""

DJANGO_URLS = '''
from django.urls import include, path, re_path
from rest_framework.routers import DefaultRouter

from app.lib.rest import rest_path
from app.views.users import get_members, create_user
from app.views import pages
from app.views.api import ItemViewSet, StatusView

router = DefaultRouter()
router.register(r"items", ItemViewSet)

v1_patterns = [
    rest_path("users", GET=get_members, POST=create_user),
    rest_path("users/<int:user_id>", GET=(get_members, {"override"})),
]

urlpatterns = [
    path("api/v1/", include(v1_patterns)),
    path("json/", include(v1_patterns)),
    re_path(r"^about/(?P<slug>[\\w-]+)/$", pages.about, name="about"),
    path("status", StatusView.as_view()),
    path("drf/", include(router.urls)),
]
urlpatterns += [path("extra", pages.extra)]
'''

FASTAPI_MAIN = '''
from fastapi import FastAPI
from app.routers import items

app = FastAPI()
app.include_router(items.router, prefix="/api")


@app.get("/ping")
def ping():
    return "pong"
'''

FASTAPI_ITEMS = '''
from fastapi import APIRouter

router = APIRouter(prefix="/items")


@router.get("/{item_id}")
async def read_item(item_id: int):
    return item_id


@router.api_route("/bulk", methods=["POST", "PUT"])
def bulk():
    pass
'''


def _write(root: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)


class GoRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, {"routers/init.go": GO_INIT, "routers/api/v1/api.go": GO_API,
                          "cmd/gin/main.go": GO_GIN, "routers/api/v1/api_test.go": GO_API.replace("/repos", "/test")})
        self.rows = go_routes.static_routes(tmp.name)
        self.by = {(r["method"], r["uri"]): r for r in self.rows}

    def test_nested_groups_under_a_mounted_route_function(self):
        r = self.by[("GET", "api/v1/repos/search")]
        self.assertEqual(r["action"], "example.com/app/routers/api/v1/repo:Search")
        self.assertEqual(r["path"], "routers/api/v1/api.go:11")
        self.assertEqual(r["source"], "code")

    def test_combo_chain_and_the_handler_after_middleware(self):
        self.assertEqual(self.by[("GET", "api/v1/repos/{owner}/{repo}")]["action"],
                         "example.com/app/routers/api/v1/repo:Get")
        self.assertEqual(self.by[("DELETE", "api/v1/repos/{owner}/{repo}")]["action"],
                         "example.com/app/routers/api/v1/repo:Delete")
        self.assertEqual(self.by[("POST", "api/v1/repos/{owner}/{repo}/transfer")]["action"],
                         "example.com/app/routers/api/v1/repo:Transfer")

    def test_a_helper_that_takes_the_router_gets_the_prefix_of_its_call(self):
        self.assertIn(("GET", "api/v1/repos/{owner}/{repo}/hooks"), self.by)

    def test_methods_gin_groups_and_net_http_patterns(self):
        self.assertIn(("GET|OPTIONS", "api/v1/version"), self.by)
        self.assertEqual(self.by[("GET", "v1/users/:id")]["action"], "cmd/gin:getUser")
        self.assertEqual(self.by[("POST", "v1/users")]["action"], "cmd/gin:createUser")
        self.assertIn(("DELETE", "items/{id}"), self.by)
        self.assertIn(("GET", "healthz"), self.by)

    def test_comments_tests_and_non_routers_are_not_routes(self):
        uris = {r["uri"] for r in self.rows}
        self.assertNotIn("commented", uris)
        self.assertNotIn("key", uris)
        self.assertFalse(any(u.startswith("api/v1/test") for u in uris))


class PythonRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, {"app/urls.py": DJANGO_URLS, "app/views/users.py": "def get_members(): pass\n",
                          "svc/main.py": FASTAPI_MAIN, "svc/app/routers/items.py": FASTAPI_ITEMS,
                          "svc/app/routers/__init__.py": "", "broken.py": "def (:\n"})
        self.rows = py_routes.static_routes(tmp.name)
        self.by = {(r["method"], r["uri"]): r for r in self.rows}

    def test_verb_keywords_under_two_includes(self):
        for base in ("api/v1", "json"):
            self.assertEqual(self.by[("GET", f"{base}/users")]["action"], "app/views/users.py:get_members")
            self.assertEqual(self.by[("POST", f"{base}/users")]["action"], "app/views/users.py:create_user")
        self.assertEqual(self.by[("GET", "json/users/{user_id}")]["action"], "app/views/users.py:get_members")

    def test_re_path_class_views_drf_and_appended_patterns(self):
        r = self.by[("GET|POST|PUT|PATCH|DELETE", "about/{slug}")]
        self.assertEqual((r["action"], r["name"]), ("app/views/pages.py:about", "about"))
        self.assertEqual(self.by[("GET|POST|PUT|PATCH|DELETE", "status")]["action"], "app/views/api.py:StatusView")
        self.assertEqual(self.by[("GET|POST", "drf/items")]["action"], "app/views/api.py:ItemViewSet")
        self.assertIn(("GET|PUT|PATCH|DELETE", "drf/items/{pk}"), self.by)
        self.assertIn(("GET|POST|PUT|PATCH|DELETE", "extra"), self.by)

    def test_fastapi_router_prefix_and_include_router(self):
        self.assertEqual(self.by[("GET", "api/items/{item_id}")]["action"], "svc/app/routers/items.py:read_item")
        self.assertIn(("POST|PUT", "api/items/bulk"), self.by)
        self.assertEqual(self.by[("GET", "ping")]["action"], "svc/main.py:ping")


class FrontendCallShapes(unittest.TestCase):
    def test_verb_named_functions_and_option_object_clients(self):
        src = ['void channel.post({', '    url: "/json/users/me/subscriptions",', '});',
               'channel.del({url: `/json/bots/${id}`});',
               'const r = await GET(`${appSubUrl}/user/search?q=1`);',
               '$.ajax({type: "PATCH", url: "/json/settings"});',
               'cache.get({key: 1});', 'const v = GET("token");']
        self.assertEqual(list(js_ts.iter_calls(src)),
                         [(2, "post", "/json/users/me/subscriptions"), (4, "delete", "/json/bots/${id}"),
                          (5, "get", "${appSubUrl}/user/search?q=1"), (6, "patch", "/json/settings")])


class GoHandlerEdges(unittest.TestCase):
    """A frontend call reaches the Go function a route names by package, though other packages have a
    function of the same name (every handler package has its `Get`)."""

    def test_the_package_folder_picks_the_function(self):
        with tempfile.TemporaryDirectory() as d:
            web = os.path.join(d, "web", "src")
            os.makedirs(web)
            with open(os.path.join(web, "repo.ts"), "w") as f:
                f.write("export const load = () => GET(`${appSubUrl}/api/v1/repos/${owner}/${name}`);\n")
            fn = lambda sf: {"id": f"api::{sf}", "label": "Get()", "repo": "api", "source_file": sf,
                             "source_location": "L5"}
            nodes = [fn("routers/api/v1/repo/repo.go"), fn("routers/api/v1/org/org.go"),
                     {"id": "web::repo_ts", "label": "repo.ts", "repo": "web", "source_file": "src/repo.ts"}]
            rows = [{"method": "GET", "uri": "api/v1/repos/{owner}/{repo}", "name": "", "middleware": [],
                     "action": "example.com/app/routers/api/v1/repo:Get", "source": "code"},
                    {"method": "GET", "uri": "api/v1/orgs/{org}", "name": "", "middleware": [],
                     "action": "example.com/app/routers/api/v1/org:Get", "source": "code"}]
            gpath, rpath = os.path.join(d, "graph.json"), os.path.join(d, "routes.api.json")
            with open(gpath, "w") as f:
                json.dump({"directed": True, "multigraph": False, "graph": {}, "links": [], "nodes": nodes}, f)
            with open(rpath, "w") as f:
                json.dump(rows, f)
            p = subprocess.run(["python3", os.path.join(BIN, "link_http.py"), "--from", "web", gpath, rpath, "api", web],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(gpath) as f:
                edges = [e for e in json.load(f)["links"] if e.get("relation") == "http_request"]
        self.assertEqual([e["target"] for e in edges], ["api::routers/api/v1/repo/repo.go"])


JAVA = """package app.controller;

@RestController
@RequestMapping("/api")
public class DeviceController extends BaseController {
    // @GetMapping("/commented")
    @PreAuthorize("hasAuthority('TENANT_ADMIN')")
    @GetMapping(value = "/device/{deviceId}", produces = "application/json")
    public Device getDeviceById(@PathVariable("deviceId") String id) {
        if (id == null) { return null; }
        return service.find(id);
    }

    @RequestMapping(value = {"/device", "/devices"}, method = RequestMethod.POST)
    @ResponseBody
    public Device saveDevice(@RequestBody Device d) { return d; }

    @DeleteMapping(DEVICE_URL)
    public void notALiteral() {}
}
"""

JAXRS = """@Path("/realms/{realm}")
public class RealmResource {
    @GET
    @Path("users/{id}")
    public User getUser() { return null; }

    @POST
    public void create() {}
}
"""

CSHARP = """namespace App.Controllers;

[Route("[controller]")]
public class BaseApiController : ControllerBase { }

/// <summary>[HttpGet("doc")] in a comment</summary>
[Authorize]
public class GenresController : BaseApiController
{
    [HttpGet]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public ActionResult<QueryResult<BaseItemDto>> GetGenres([FromQuery] Guid? userId) => Ok();

    [HttpGet("{genreName}")]
    public async Task<ActionResult<BaseItemDto>> GetGenre([FromRoute, Required] string genreName) { return Ok(); }

    [HttpPost("/System/Restart"), Authorize(Policy = "Admin")]
    public void Restart() { }
}

[Route("api/v2/[controller]/[action]")]
public class ReportsController : ControllerBase
{
    [HttpPut]
    public IActionResult Refresh() => Ok();
}

public static class Endpoints
{
    public static void Map(WebApplication app)
    {
        var api = app.MapGroup("/api");
        api.MapGet("/health", Health.Check);
    }
}
"""

RUST = r"""
// .route("/commented", get().to(nope))
pub fn config(cfg: &mut ServiceConfig) {
  cfg.service(
    scope("/api/v4")
      .service(
        scope("/site")
          .route("", get().to(get_site))
          .route("/icon", post().to(upload_site_icon)),
      )
      .route("/modlog", get().to(get_mod_log))
      .service(resource("/search").route(get().to(search))),
  );
}

fn lifetime<'a>(x: &'a str) -> &'a str { x }

#[get("/feeds/{name}.xml")]
async fn get_feed(name: web::Path<String>) -> HttpResponse { todo!() }

pub fn app() -> Router {
    Router::new().route("/items", get(list_items).post(create_item)).nest("/admin", Router::new().route("/users", get(admin::list_users)))
}
"""


class JavaDotnetRustRoutes(unittest.TestCase):
    def rows(self, files: dict[str, str], reader) -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, files)
        return {(r["method"], r["uri"]): r for r in reader.static_routes(tmp.name)}

    def test_spring_and_jaxrs(self):
        by = self.rows({"src/DeviceController.java": JAVA, "src/RealmResource.java": JAXRS}, java_routes)
        self.assertEqual(by[("GET", "api/device/{deviceId}")]["action"], "src/DeviceController.java:getDeviceById")
        self.assertEqual(by[("POST", "api/devices")]["action"], "src/DeviceController.java:saveDevice")
        self.assertIn(("POST", "api/device"), by)
        self.assertEqual(by[("GET", "realms/{realm}/users/{id}")]["action"], "src/RealmResource.java:getUser")
        self.assertIn(("POST", "realms/{realm}"), by)
        self.assertFalse(any("commented" in u for _, u in by))
        self.assertFalse(any(r["action"].endswith("notALiteral") for r in by.values()))

    def test_aspnet_attributes_inherited_route_tokens_and_minimal_apis(self):
        by = self.rows({"Api/Controllers.cs": CSHARP}, dotnet_routes)
        self.assertEqual(by[("GET", "Genres")]["action"], "Api/Controllers.cs:GetGenres")
        self.assertEqual(by[("GET", "Genres/{genreName}")]["action"], "Api/Controllers.cs:GetGenre")
        self.assertIn(("POST", "System/Restart"), by)          # a template from the root ignores [Route]
        self.assertIn(("PUT", "api/v2/Reports/Refresh"), by)
        self.assertEqual(by[("GET", "api/health")]["action"], "Api/Controllers.cs:Check")
        self.assertNotIn(("GET", "Genres/doc"), by)

    def test_actix_scopes_resources_attributes_and_axum(self):
        by = self.rows({"crates/routes/src/lib.rs": RUST}, rust_routes)
        self.assertEqual(by[("GET", "api/v4/site")]["action"], "get_site")
        self.assertIn(("POST", "api/v4/site/icon"), by)
        self.assertIn(("GET", "api/v4/modlog"), by)
        self.assertEqual(by[("GET", "api/v4/search")]["action"], "search")
        self.assertEqual(by[("GET", "feeds/{name}.xml")]["action"], "get_feed")
        self.assertEqual(by[("POST", "items")]["action"], "create_item")
        self.assertEqual(by[("GET", "admin/users")]["action"], "list_users")
        self.assertFalse(any("commented" in u for _, u in by))


class GeneratedClients(unittest.TestCase):
    def test_verb_enum_before_the_path_and_sdk_operations(self):
        src = ['return this.wrapper<object, GetSiteResponse>(', '      HttpType.Get,', '      "/site",',
               '>(HttpType.Post, "/post/report", form, options);',
               'const r = await getItemsApi(api).getItems({ userId });']
        self.assertEqual(list(js_ts.iter_calls(src)),
                         [(3, "get", "/site"), (4, "post", "/post/report"), (5, "*", "op:getItems@Items")])


if __name__ == "__main__":
    unittest.main()
