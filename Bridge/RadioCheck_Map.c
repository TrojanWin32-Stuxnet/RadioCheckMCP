// World Editor access for the map_* MCP tools: read the open world, and create, change, delete and select entities.
// Every change runs inside BeginEntityAction/EndEntityAction, so each tool call is one step in the World Editor's
// undo history (Edit > Undo; reloading scripts reloads the world and clears that history).
// Nothing here saves the world: changes stay in the editor until you save them yourself.
// Entities are found by name, or by ID when the name is empty (many map entities have no name).
// Install: copy to <your mod>/Scripts/WorkbenchGame/RadioCheck/, then reload scripts.

class RadioCheck_MapHelper
{
	static const int VALUE_LIMIT = 2000;	// characters per property value
	static const int BYTE_BUDGET = 300000;	// Workbench drops NET API replies over 512 KB

	static WorldEditorAPI GetApi()
	{
		WorldEditor worldEditor = Workbench.GetModule(WorldEditor);
		if (!worldEditor)
			return null;

		return worldEditor.GetApi();
	}

	// EntityID prints as "0x0000000100000002 {}"; keep the hex part
	static string IdText(IEntitySource src)
	{
		string text = src.GetID().ToString();
		int space = text.IndexOf(" ");
		if (space > 0)
			text = text.Substring(0, space);

		return text;
	}

	static IEntitySource FindEntity(WorldEditorAPI api, string name, int idHi, int idLo)
	{
		if (!name.IsEmpty())
			return api.FindEntityByName(name);

		return api.FindEntityByID(EntityID.FromInt(idHi, idLo));
	}

	// World position: the live entity's origin, or the coords property if it has no live entity
	static vector Position(WorldEditorAPI api, IEntitySource src)
	{
		IEntity entity = api.SourceToEntity(src);
		if (entity)
			return entity.GetOrigin();

		vector coords;
		src.Get("coords", coords);
		return coords;
	}

	static string Clip(string text)
	{
		if (text.Length() > VALUE_LIMIT)
			return text.Substring(0, VALUE_LIMIT) + "...";

		return text;
	}

	static string JoinFloats(array<float> values)
	{
		array<string> parts = {};
		foreach (float value : values)
		{
			parts.Insert(value.ToString());
		}
		return string.Join(",", parts, false);
	}

	static string JoinInts(array<int> values)
	{
		array<string> parts = {};
		foreach (int value : values)
		{
			parts.Insert(value.ToString());
		}
		return string.Join(",", parts, false);
	}

	static string JoinBools(array<bool> values)
	{
		array<string> parts = {};
		foreach (bool value : values)
		{
			parts.Insert(value.ToString());
		}
		return string.Join(",", parts, false);
	}

	static string JoinVectors(array<vector> values)
	{
		array<string> parts = {};
		foreach (vector value : values)
		{
			parts.Insert(value.ToString(false));
		}
		return string.Join(",", parts, false);
	}

	// A property's value as text, in the format SetVariableValue accepts where there is one
	static string ValueText(BaseContainer container, int index)
	{
		string varName = container.GetVarName(index);
		bool boolValue;
		float floatValue;
		int intValue;
		string stringValue;
		vector vectorValue;
		array<bool> boolValues = {};
		array<float> floatValues = {};
		array<int> intValues = {};
		array<string> stringValues = {};
		array<vector> vectorValues = {};
		BaseContainer objectValue;
		BaseContainerList objectValues;

		DataVarType type = container.GetDataVarType(index);
		switch (type)
		{
			case DataVarType.BOOLEAN:
				container.Get(varName, boolValue);
				return boolValue.ToString();

			case DataVarType.SCALAR:
				container.Get(varName, floatValue);
				return floatValue.ToString();

			case DataVarType.INTEGER:
			case DataVarType.FLAGS:
				container.Get(varName, intValue);
				return intValue.ToString();

			case DataVarType.STRING:
			case DataVarType.RESOURCE_NAME:
				container.Get(varName, stringValue);
				return Clip(stringValue);

			case DataVarType.VECTOR3:
				container.Get(varName, vectorValue);
				return vectorValue.ToString(false);

			case DataVarType.OBJECT:
				objectValue = container.GetObject(varName);
				if (!objectValue)
					return "(none)";

				return "(" + objectValue.GetClassName() + ")";

			case DataVarType.OBJECT_ARRAY:
				objectValues = container.GetObjectArray(varName);
				if (!objectValues)
					return "(0 objects)";

				return "(" + objectValues.Count().ToString() + " objects)";

			case DataVarType.BOOLEAN_ARRAY:
				container.Get(varName, boolValues);
				return Clip(JoinBools(boolValues));

			case DataVarType.SCALAR_ARRAY:
				container.Get(varName, floatValues);
				return Clip(JoinFloats(floatValues));

			case DataVarType.INTEGER_ARRAY:
				container.Get(varName, intValues);
				return Clip(JoinInts(intValues));

			case DataVarType.STRING_ARRAY:
			case DataVarType.RESOURCE_NAME_ARRAY:
				container.Get(varName, stringValues);
				return Clip(string.Join(",", stringValues, false));

			case DataVarType.VECTOR3_ARRAY:
				container.Get(varName, vectorValues);
				return Clip(JoinVectors(vectorValues));
		}

		return "(" + typename.EnumToString(DataVarType, type) + ")";
	}

	// Starts an undo step unless one is already open; returns whether EndAction has to close it
	static bool BeginAction(WorldEditorAPI api, string label)
	{
		if (api.IsDoingEditAction())
			return false;

		return api.BeginEntityAction("Radio Check: " + label);
	}

	static void EndAction(WorldEditorAPI api, bool started, string label)
	{
		if (started)
			api.EndEntityAction("Radio Check: " + label);
	}
}

// One entity per row, for lists
class RadioCheck_MapEntityList : JsonApiStruct
{
	ref array<string> ids = {};
	ref array<string> names = {};
	ref array<string> classes = {};
	ref array<string> prefabs = {};
	ref array<string> positions = {};
	ref array<string> layers = {};

	void RegisterList()
	{
		RegV("ids");
		RegV("names");
		RegV("classes");
		RegV("prefabs");
		RegV("positions");
		RegV("layers");
	}

	int AddEntity(WorldEditorAPI api, IEntitySource src)
	{
		string prefab = SCR_BaseContainerTools.GetPrefabResourceName(src);
		string layer = api.GetEntitySubsceneLayer(src.GetSubScene(), src);
		ids.Insert(RadioCheck_MapHelper.IdText(src));
		names.Insert(src.GetName());
		classes.Insert(src.GetClassName());
		prefabs.Insert(prefab);
		positions.Insert(RadioCheck_MapHelper.Position(api, src).ToString(false));
		layers.Insert(layer);
		return src.GetName().Length() + prefab.Length() + layer.Length() + src.GetClassName().Length() + 80;
	}
}

// --- map_status ------------------------------------------------------------------------------

class RadioCheck_MapInfoRequest : JsonApiStruct
{
}

class RadioCheck_MapInfoResponse : JsonApiStruct
{
	bool open;
	string world;
	int entityCount;
	int selectedCount;
	string activeLayer;
	bool hasTerrain;
	string terrainMin;
	string terrainMax;
	bool gameMode;
	bool prefabEditMode;

	void RadioCheck_MapInfoResponse()
	{
		RegV("open");
		RegV("world");
		RegV("entityCount");
		RegV("selectedCount");
		RegV("activeLayer");
		RegV("hasTerrain");
		RegV("terrainMin");
		RegV("terrainMax");
		RegV("gameMode");
		RegV("prefabEditMode");
	}
}

class RadioCheck_MapInfo : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapInfoRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapInfoResponse response = new RadioCheck_MapInfoResponse();
		WorldEditor worldEditor = Workbench.GetModule(WorldEditor);
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		api.GetWorldPath(response.world);
		response.entityCount = api.GetEditorEntityCount();
		response.selectedCount = api.GetSelectedEntitiesCount();
		response.activeLayer = api.GetActiveSubsceneLayer(api.GetCurrentSubScene());
		vector mins, maxs;
		response.hasTerrain = worldEditor.GetTerrainBounds(mins, maxs);
		response.terrainMin = mins.ToString(false);
		response.terrainMax = maxs.ToString(false);
		response.gameMode = api.IsGameMode();
		response.prefabEditMode = api.IsPrefabEditMode();
		return response;
	}
}

// --- map_find_entities -------------------------------------------------------------------------

class RadioCheck_MapFindRequest : JsonApiStruct
{
	string name;		// lowercase text the name must contain
	string type;		// lowercase text the class or prefab must contain
	bool useNear;
	string near;		// "x y z"
	bool nearXZ;		// measure distance on the ground only
	float radius;
	bool selectedOnly;
	int limit;

	void RadioCheck_MapFindRequest()
	{
		RegV("name");
		RegV("type");
		RegV("useNear");
		RegV("near");
		RegV("nearXZ");
		RegV("radius");
		RegV("selectedOnly");
		RegV("limit");
	}
}

class RadioCheck_MapFindResponse : RadioCheck_MapEntityList
{
	bool open;
	int scanned;
	int total;
	bool truncated;

	void RadioCheck_MapFindResponse()
	{
		RegV("open");
		RegV("scanned");
		RegV("total");
		RegV("truncated");
		RegisterList();
	}
}

class RadioCheck_MapFind : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapFindRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapFindRequest req = RadioCheck_MapFindRequest.Cast(request);
		RadioCheck_MapFindResponse response = new RadioCheck_MapFindResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		vector center = req.near.ToVector();
		int count;
		if (req.selectedOnly)
			count = api.GetSelectedEntitiesCount();
		else
			count = api.GetEditorEntityCount();

		int bytes;
		IEntitySource src;
		string text;
		float distance;
		for (int i = 0; i < count; i++)
		{
			if (req.selectedOnly)
				src = api.GetSelectedEntity(i);
			else
				src = api.GetEditorEntity(i);

			if (!src)
				continue;

			response.scanned++;
			if (!req.name.IsEmpty())
			{
				text = src.GetName();
				text.ToLower();
				if (!text.Contains(req.name))
					continue;
			}

			if (!req.type.IsEmpty())
			{
				text = src.GetClassName() + " " + SCR_BaseContainerTools.GetPrefabResourceName(src);
				text.ToLower();
				if (!text.Contains(req.type))
					continue;
			}

			if (req.useNear)
			{
				if (req.nearXZ)
					distance = vector.DistanceXZ(center, RadioCheck_MapHelper.Position(api, src));
				else
					distance = vector.Distance(center, RadioCheck_MapHelper.Position(api, src));

				if (distance > req.radius)
					continue;
			}

			response.total++;
			if (response.ids.Count() >= req.limit || bytes >= RadioCheck_MapHelper.BYTE_BUDGET)
			{
				response.truncated = true;
				continue;
			}

			bytes += response.AddEntity(api, src);
		}

		return response;
	}
}

// --- map_get_entity ----------------------------------------------------------------------------

class RadioCheck_MapEntityRequest : JsonApiStruct
{
	string entity;	// name; empty to use the ID
	int idHi;
	int idLo;
	bool allProperties;

	void RadioCheck_MapEntityRequest()
	{
		RegV("entity");
		RegV("idHi");
		RegV("idLo");
		RegV("allProperties");
	}
}

class RadioCheck_MapEntityResponse : JsonApiStruct
{
	bool open;
	bool found;
	string id;
	string name;
	string className;
	string prefab;
	string position;
	string layer;
	string parent;
	int children;
	bool truncated;
	ref array<string> components = {};
	// One row per property: owner is "" for the entity itself, else the component's class and index
	ref array<string> propOwners = {};
	ref array<string> propNames = {};
	ref array<string> propValues = {};
	ref array<int> propSetHere = {};

	void RadioCheck_MapEntityResponse()
	{
		RegV("open");
		RegV("found");
		RegV("id");
		RegV("name");
		RegV("className");
		RegV("prefab");
		RegV("position");
		RegV("layer");
		RegV("parent");
		RegV("children");
		RegV("truncated");
		RegV("components");
		RegV("propOwners");
		RegV("propNames");
		RegV("propValues");
		RegV("propSetHere");
	}

	protected int m_iBytes;

	void AddProperties(BaseContainer container, string owner, bool all)
	{
		string varName;
		string value;
		bool setHere;
		for (int i = 0, count = container.GetNumVars(); i < count; i++)
		{
			varName = container.GetVarName(i);
			setHere = container.IsVariableSetDirectly(varName);
			if (!all && !setHere)
				continue;

			if (m_iBytes >= RadioCheck_MapHelper.BYTE_BUDGET)
			{
				truncated = true;
				return;
			}

			value = RadioCheck_MapHelper.ValueText(container, i);
			m_iBytes += owner.Length() + varName.Length() + value.Length() + 20;
			propOwners.Insert(owner);
			propNames.Insert(varName);
			propValues.Insert(value);
			if (setHere)
				propSetHere.Insert(1);
			else
				propSetHere.Insert(0);
		}
	}
}

class RadioCheck_MapEntity : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapEntityRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapEntityRequest req = RadioCheck_MapEntityRequest.Cast(request);
		RadioCheck_MapEntityResponse response = new RadioCheck_MapEntityResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		IEntitySource src = RadioCheck_MapHelper.FindEntity(api, req.entity, req.idHi, req.idLo);
		if (!src)
			return response;

		response.found = true;
		response.id = RadioCheck_MapHelper.IdText(src);
		response.name = src.GetName();
		response.className = src.GetClassName();
		response.prefab = SCR_BaseContainerTools.GetPrefabResourceName(src);
		response.position = RadioCheck_MapHelper.Position(api, src).ToString(false);
		response.layer = api.GetEntitySubsceneLayer(src.GetSubScene(), src);
		response.children = src.GetNumChildren();

		BaseContainer parentContainer = src.GetParent();
		if (parentContainer)
		{
			IEntitySource parent = parentContainer.ToEntitySource();
			if (parent)
			{
				response.parent = parent.GetName();
				if (response.parent.IsEmpty())
					response.parent = RadioCheck_MapHelper.IdText(parent);
			}
		}

		response.AddProperties(src, string.Empty, req.allProperties);
		IEntityComponentSource component;
		for (int i = 0, count = src.GetComponentCount(); i < count; i++)
		{
			component = src.GetComponent(i);
			response.components.Insert(component.GetClassName());
			response.AddProperties(component, component.GetClassName() + "#" + i.ToString(), req.allProperties);
		}

		return response;
	}
}

// --- map_create_entity -------------------------------------------------------------------------

class RadioCheck_MapCreateRequest : JsonApiStruct
{
	string prefab;		// prefab resource name or entity class
	string name;
	string position;	// "x y z"
	string angles;		// "x y z" in degrees
	bool onGround;		// put it on the terrain at x, z

	void RadioCheck_MapCreateRequest()
	{
		RegV("prefab");
		RegV("name");
		RegV("position");
		RegV("angles");
		RegV("onGround");
	}
}

class RadioCheck_MapCreateResponse : RadioCheck_MapEntityList
{
	bool open;
	bool created;
	string error;

	void RadioCheck_MapCreateResponse()
	{
		RegV("open");
		RegV("created");
		RegV("error");
		RegisterList();
	}
}

class RadioCheck_MapCreate : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapCreateRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapCreateRequest req = RadioCheck_MapCreateRequest.Cast(request);
		RadioCheck_MapCreateResponse response = new RadioCheck_MapCreateResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		if (api.IsGameMode())
		{
			response.error = "The World Editor is in play mode. Stop it to edit the map.";
			return response;
		}

		// A prefab path without its {GUID}: Workbench's resource database knows it, and returns an unknown path unchanged
		string prefab = req.prefab;
		if (prefab.EndsWith(".et") && !prefab.StartsWith("{"))
		{
			prefab = Workbench.GetResourceName(prefab);
			if (!prefab.StartsWith("{"))
			{
				response.error = "No prefab '" + req.prefab + "' in the game's data. Use game_list_files to find it.";
				return response;
			}
		}

		vector position = req.position.ToVector();
		if (req.onGround)
		{
			float groundY;
			if (api.TryGetTerrainSurfaceY(position[0], position[2], groundY))
				position[1] = groundY;
		}

		bool started = RadioCheck_MapHelper.BeginAction(api, "create entity");
		IEntitySource src = api.CreateEntity(prefab, req.name, api.GetCurrentEntityLayerId(), null, position, req.angles.ToVector());
		RadioCheck_MapHelper.EndAction(api, started, "create entity");

		if (!src)
		{
			response.error = "The World Editor couldn't create '" + req.prefab + "'. Check that the prefab or class exists.";
			return response;
		}

		response.created = true;
		response.AddEntity(api, src);
		return response;
	}
}

// --- map_set_property --------------------------------------------------------------------------

class RadioCheck_MapSetRequest : JsonApiStruct
{
	string entity;
	int idHi;
	int idLo;
	string component;	// component class name; empty for the entity itself
	string property;
	string value;

	void RadioCheck_MapSetRequest()
	{
		RegV("entity");
		RegV("idHi");
		RegV("idLo");
		RegV("component");
		RegV("property");
		RegV("value");
	}
}

class RadioCheck_MapSetResponse : JsonApiStruct
{
	bool open;
	bool found;
	bool changed;
	string oldValue;
	string newValue;
	string error;

	void RadioCheck_MapSetResponse()
	{
		RegV("open");
		RegV("found");
		RegV("changed");
		RegV("oldValue");
		RegV("newValue");
		RegV("error");
	}
}

class RadioCheck_MapSet : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapSetRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapSetRequest req = RadioCheck_MapSetRequest.Cast(request);
		RadioCheck_MapSetResponse response = new RadioCheck_MapSetResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		if (api.IsGameMode())
		{
			response.error = "The World Editor is in play mode. Stop it to edit the map.";
			return response;
		}

		IEntitySource src = RadioCheck_MapHelper.FindEntity(api, req.entity, req.idHi, req.idLo);
		if (!src)
			return response;

		response.found = true;
		BaseContainer target = src;
		array<ref ContainerIdPathEntry> path = {};
		if (!req.component.IsEmpty())
		{
			target = null;
			string wanted = req.component;
			wanted.ToLower();
			string className;
			for (int i = 0, count = src.GetComponentCount(); i < count; i++)
			{
				className = src.GetComponent(i).GetClassName();
				className.ToLower();
				if (className == wanted)
				{
					target = src.GetComponent(i);
					path.Insert(new ContainerIdPathEntry("components", i));
					break;
				}
			}

			if (!target)
			{
				response.error = "The entity has no '" + req.component + "' component.";
				return response;
			}
		}

		int index = target.GetVarIndex(req.property);
		if (index < 0)
		{
			response.error = "No property '" + req.property + "' there.";
			return response;
		}

		response.oldValue = RadioCheck_MapHelper.ValueText(target, index);
		bool started = RadioCheck_MapHelper.BeginAction(api, "set " + req.property);
		response.changed = api.SetVariableValue(src, path, req.property, req.value);
		RadioCheck_MapHelper.EndAction(api, started, "set " + req.property);

		// Read it back from the (possibly re-created) source
		src = RadioCheck_MapHelper.FindEntity(api, req.entity, req.idHi, req.idLo);
		if (src && req.component.IsEmpty())
			response.newValue = RadioCheck_MapHelper.ValueText(src, src.GetVarIndex(req.property));
		else if (src && path.Count() > 0)
			response.newValue = RadioCheck_MapHelper.ValueText(src.GetComponent(path[0].Index), index);

		if (!response.changed)
			response.error = "The World Editor didn't accept '" + req.value + "' for " + req.property + ".";

		return response;
	}
}

// --- map_delete_entities and map_select ----------------------------------------------------------

class RadioCheck_MapEntitiesRequest : JsonApiStruct
{
	ref array<string> entities = {};	// names; "" to use the ID at the same index
	ref array<int> idHi = {};
	ref array<int> idLo = {};
	bool focus;

	void RadioCheck_MapEntitiesRequest()
	{
		RegV("entities");
		RegV("idHi");
		RegV("idLo");
		RegV("focus");
	}

	// Fills found with the entities that exist and returns the indexes of the ones that don't
	array<int> Resolve(WorldEditorAPI api, notnull array<IEntitySource> found)
	{
		array<int> missing = {};
		IEntitySource src;
		for (int i = 0, count = entities.Count(); i < count; i++)
		{
			src = RadioCheck_MapHelper.FindEntity(api, entities[i], idHi[i], idLo[i]);
			if (src)
				found.Insert(src);
			else
				missing.Insert(i);
		}
		return missing;
	}
}

class RadioCheck_MapEntitiesResponse : JsonApiStruct
{
	bool open;
	int done;
	ref array<int> missing = {};
	string error;

	void RadioCheck_MapEntitiesResponse()
	{
		RegV("open");
		RegV("done");
		RegV("missing");
		RegV("error");
	}
}

class RadioCheck_MapDelete : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapEntitiesRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapEntitiesRequest req = RadioCheck_MapEntitiesRequest.Cast(request);
		RadioCheck_MapEntitiesResponse response = new RadioCheck_MapEntitiesResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		if (api.IsGameMode())
		{
			response.error = "The World Editor is in play mode. Stop it to edit the map.";
			return response;
		}

		array<IEntitySource> found = {};
		response.missing = req.Resolve(api, found);
		if (found.IsEmpty())
			return response;

		bool started = RadioCheck_MapHelper.BeginAction(api, "delete entities");
		if (api.DeleteEntities(found))
			response.done = found.Count();
		RadioCheck_MapHelper.EndAction(api, started, "delete entities");
		return response;
	}
}

class RadioCheck_MapSelect : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_MapEntitiesRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_MapEntitiesRequest req = RadioCheck_MapEntitiesRequest.Cast(request);
		RadioCheck_MapEntitiesResponse response = new RadioCheck_MapEntitiesResponse();
		WorldEditorAPI api = RadioCheck_MapHelper.GetApi();
		if (!api)
			return response;

		response.open = true;
		array<IEntitySource> found = {};
		response.missing = req.Resolve(api, found);
		api.ClearEntitySelection();
		foreach (IEntitySource src : found)
		{
			api.AddToEntitySelection(src);
		}
		api.UpdateSelectionGui();
		response.done = found.Count();

		if (req.focus && !found.IsEmpty())
		{
			// Look at the first one from 15 m back and 8 m up
			vector target = RadioCheck_MapHelper.Position(api, found[0]);
			vector offset = "0 8 -15";
			vector camera = target + offset;
			api.SetCamera(camera, (target - camera).Normalized());
		}

		return response;
	}
}
